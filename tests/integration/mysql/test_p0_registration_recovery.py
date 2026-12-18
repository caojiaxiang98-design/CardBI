"""Register-only restart and exact intent authority recovery (synthetic MySQL)."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta, timezone
from threading import Event
from types import SimpleNamespace
import re

import pytest
from pymysql.err import OperationalError as PyMySqlOperationalError
from sqlalchemy import Connection, event

from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.repository import (
    P0CampaignIntegrityError,
    P0CampaignRepository,
    P0CampaignStoppedError,
)
from tests.integration.mysql.test_p0_campaign import (
    _attach_exact_source,
    _commit_loss_engine,
    _create_intent,
    _database_now,
    _insert_matching_round2_and_input_evidence,
    p0_repository as p0_repository,
)
from tests.integration.mysql.test_p0_current_authorization import (
    BINDING_SQL,
    _approval_call,
    _converged_test_roles,
    _create_intent_without_approval,
    _halt,
    _record_initial_approval,
    _renewal,
)

pytestmark = pytest.mark.integration


def test_register_noop_returns_current_cache_with_an_old_rr_snapshot(
    p0_repository, mysql_engine, monkeypatch
):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.connect().execution_options(isolation_level="REPEATABLE READ") as stale:
        transaction = stale.begin()
        assert (
            stale.exec_driver_sql(
                "SELECT formal_launch_consumed FROM p0_campaign_unit WHERE ordinal=1"
            ).scalar_one()
            == 0
        )
        with mysql_engine.begin() as connection:
            unit, attempt, _, _ = _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                source_run_id=intent.intent_token,
                omit_package=True,
                include_input=False,
            )
        _attach_exact_source(
            p0_repository,
            manifest,
            intent.intent_token,
            smartbi_unit_id=unit,
            smartbi_attempt_id=attempt,
            smartbi_package_id=None,
        )
        expected = p0_repository.inspect(manifest.campaign_id)
        before = _controls(mysql_engine)

        @contextmanager
        def existing_transaction():
            yield stale
            transaction.commit()

        with monkeypatch.context() as patch:
            patch.setattr(mysql_engine, "begin", existing_transaction)
            assert p0_repository.register(manifest) == expected
    assert _controls(mysql_engine) == before


def _hide_intent_result(monkeypatch, engine, after_commit=None, *, boundary="after_commit"):
    """Hide the result and inject a commit-boundary outcome for exact recovery tests."""
    original = Connection.execute
    original_commit = engine.dialect.do_commit
    trigger = [False]

    class MissingResult:
        def __init__(self, result):
            self.result = result

        def mappings(self):
            return self

        def one_or_none(self):
            return None

        def close(self):
            self.result.close()

    def execute(connection, statement, *args, **kwargs):
        result = original(connection, statement, *args, **kwargs)
        if str(statement).startswith(
            ("CALL create_p0_execution_intent", "CALL recover_p0_execution_intent")
        ) and not getattr(execute, "hidden", False):
            execute.hidden = True
            trigger[0] = True
            return MissingResult(result)
        return result

    def commit(connection):
        if not trigger[0]:
            original_commit(connection)
            return
        trigger[0] = False
        if boundary == "before_commit":
            connection.rollback()
        else:
            original_commit(connection)
        if after_commit is not None:
            after_commit()
        if boundary == "before_commit":
            raise PyMySqlOperationalError(2013, "synthetic lost commit acknowledgement")

    monkeypatch.setattr(Connection, "execute", execute)
    monkeypatch.setattr(engine.dialect, "do_commit", commit)


def _controls(engine):
    with engine.connect() as connection:
        return connection.exec_driver_sql("SELECT * FROM p0_campaign_unit ORDER BY ordinal").all()


@pytest.mark.parametrize("cut", ["attempt", "package", "input"])
@pytest.mark.parametrize("recensus", [False, True])
def test_register_alone_adopts_exact_post_intent_cut(p0_repository, mysql_engine, cut, recensus):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        unit, attempt, package, input_id = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id=intent.intent_token,
            omit_package=cut == "attempt",
            include_input=cut == "input",
        )
    if recensus:
        with pytest.raises(P0CampaignStoppedError):
            _create_intent(p0_repository, manifest)
    recovered = p0_repository.register(manifest).units[0]
    assert (
        recovered.smartbi_unit_id,
        recovered.smartbi_attempt_id,
        recovered.smartbi_package_id,
        recovered.intent_token,
        recovered.input_version_id,
    ) == (
        unit,
        attempt,
        package,
        intent.intent_token,
        input_id.hex() if input_id else None,
    )
    assert recovered.formal_launch_consumed
    assert recovered.control_state == ("complete" if cut == "input" else "halted")
    assert (
        recovered.cli_row_count,
        recovered.cli_total_rows,
        recovered.parsed_row_count,
        recovered.manifest_raw_row_count,
    ) == ((None,) * 4 if cut == "attempt" else (7,) * 4)
    before = _controls(mysql_engine)
    assert p0_repository.register(manifest).units[0] == recovered
    assert _controls(mysql_engine) == before
    assert p0_repository.inspect_intent(intent.intent_token) == intent
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 1
        )
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt"
            ).scalar_one()
            == 1
        )


def test_register_recovery_replays_adoption_after_before_commit_loss(p0_repository, mysql_engine):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id=intent.intent_token,
        )

    loss = _commit_loss_engine(mysql_engine, "before_commit")
    try:
        recovered = P0CampaignRepository(loss).register(manifest).units[0]
    finally:
        loss.dispose()

    assert recovered.control_state == "complete"
    assert recovered.input_version_id is not None
    persisted = p0_repository.inspect(manifest.campaign_id)
    assert persisted is not None
    assert persisted.units[0] == recovered


def test_converged_migration_registers_repeats_and_adopts_without_direct_update(
    p0_repository, mysql_engine
):
    manifest = build_round3_manifest()
    with _converged_test_roles(mysql_engine) as roles:
        migration = P0CampaignRepository(roles["migration"])

        def safe_diagnostic(context):
            error = context.original_exception
            code = error.args[0]
            objects = re.findall(r"(?:table|routine|column) '([a-z0-9_.]+)'", str(error.args[1]))
            signal = str(error.args[1]) if code == 1644 else ""
            if not signal.startswith("P0 "):
                signal = ""
            pytest.fail(f"registration boundary code={code}, objects={objects}, signal={signal}")

        event.listen(roles["migration"], "handle_error", safe_diagnostic)
        first = migration.register(manifest)
        event.remove(roles["migration"], "handle_error", safe_diagnostic)
        before = _controls(mysql_engine)
        assert migration.register(manifest) == first
        assert _controls(mysql_engine) == before
        _record_initial_approval(roles["operator"], manifest)
        intent = _create_intent_without_approval(P0CampaignRepository(roles["collector"]), manifest)
        with mysql_engine.begin() as connection:
            _insert_matching_round2_and_input_evidence(
                connection, manifest, source_run_id=intent.intent_token
            )
        assert migration.register(manifest).units[0].control_state == "complete"
        before = _controls(mysql_engine)
        migration.register(manifest)
        assert _controls(mysql_engine) == before
        from sqlalchemy.exc import DBAPIError

        with roles["migration"].connect() as connection:
            for sql in (
                "UPDATE p0_campaign_unit SET updated_at_utc=updated_at_utc WHERE 1=0",
                "SELECT * FROM p0_continuation_audit",
                "SELECT * FROM p0_managed_node_approval",
                "CALL create_p0_execution_intent(REPEAT('a',64),'x',1,REPEAT('b',64),REPEAT('c',64),'1',"
                + BINDING_SQL
                + ",UTC_TIMESTAMP(6))",
            ):
                with pytest.raises(DBAPIError) as denied:
                    connection.exec_driver_sql(sql)
                assert denied.value.orig.args[0] in {1142, 1143, 1370}
                connection.rollback()
        for role in ("collector", "ingestion", "operator"):
            with roles[role].connect() as connection:
                with pytest.raises(DBAPIError):
                    connection.exec_driver_sql(
                        "CALL reconcile_p0_registration_evidence('x',REPEAT('a',64))"
                    )


@pytest.mark.parametrize(
    "change", ["approval_same", "approval_different", "halt", "exact", "foreign", "unknown"]
)
@pytest.mark.parametrize("boundary", ["lost_ack", "no_result"])
def test_ordinal_two_lost_ack_rechecks_current_authority(
    p0_repository, mysql_engine, change, boundary, monkeypatch
):
    manifest, first, *_ = _halt(p0_repository, mysql_engine)
    p0_repository.record_continuation(_renewal(mysql_engine, manifest))
    token = "8" * 64
    changed = []

    def invalidate():
        with mysql_engine.begin() as connection:
            if change.startswith("approval"):
                connection.exec_driver_sql(
                    *_approval_call(
                        manifest,
                        approval_token="f" * 64,
                        attestation_sha256="1" * 64,
                        readiness_sha256="c" * 64 if change == "approval_same" else "2" * 64,
                        created_at=_database_now(mysql_engine),
                    ),
                ).close()
            elif change == "halt":
                # A genuine immutable package extension advances the first halt.
                unit, attempt = connection.exec_driver_sql(
                    "SELECT smartbi_unit_id,smartbi_attempt_id FROM p0_campaign_unit WHERE ordinal=1"
                ).one()
                identity = f"card_order2.v1/{manifest.units[0].batch_identity.institution_id}/2026-08-01/{first.intent_token}"
                connection.exec_driver_sql(
                    "INSERT INTO smartbi_package (unit_id,attempt_id,relative_identity,package_sha256,verified_at_utc,confirmed_at_utc,cli_row_count,cli_total_rows,parsed_row_count,manifest_raw_row_count) VALUES (%s,%s,%s,%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),7,7,7,7)",
                    (unit, attempt, identity, b"p" * 32),
                )
                connection.exec_driver_sql(
                    "UPDATE smartbi_extraction_attempt SET package_candidate_identity=%s,package_candidate_sha256=%s WHERE attempt_id=%s",
                    (identity, b"p" * 32, attempt),
                )
            else:
                target_manifest = SimpleNamespace(units=(manifest.units[1],))
                _, attempt, _, _ = _insert_matching_round2_and_input_evidence(
                    connection,
                    target_manifest,
                    source_run_id=token if change != "foreign" else "7" * 64,
                    omit_package=True,
                    include_input=False,
                )
                if change == "unknown":
                    connection.exec_driver_sql(
                        "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown',source_effect_unknown_at_utc=UTC_TIMESTAMP(6) WHERE attempt_id=%s",
                        (attempt,),
                    )
        if change == "halt":
            with mysql_engine.connect() as connection:
                unit, attempt, package = connection.exec_driver_sql(
                    "SELECT unit_id,attempt_id,package_id FROM smartbi_package"
                ).one()
            _attach_exact_source(
                p0_repository,
                manifest,
                first.intent_token,
                smartbi_unit_id=unit,
                smartbi_attempt_id=attempt,
                smartbi_package_id=package,
            )

        changed.append(change)

    if boundary == "no_result":
        _hide_intent_result(monkeypatch, mysql_engine, invalidate)
        loss = mysql_engine
    else:
        loss = _commit_loss_engine(mysql_engine, "after_commit", invalidate)
    try:
        with pytest.raises((P0CampaignStoppedError, P0CampaignIntegrityError)):
            _create_intent_without_approval(
                P0CampaignRepository(loss, token_factory=lambda: token), manifest
            )
    finally:
        if loss is not mysql_engine:
            loss.dispose()
    assert changed == [change]
    fact = p0_repository.inspect_intent(token)
    assert fact is not None and fact.ordinal == 2
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 2
        )


def test_no_result_recovery_returns_same_committed_fact_only(
    p0_repository, mysql_engine, monkeypatch
):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    _hide_intent_result(monkeypatch, mysql_engine)
    token = "6" * 64
    recovered = _create_intent(
        P0CampaignRepository(mysql_engine, token_factory=lambda: token), manifest
    )
    assert recovered == p0_repository.inspect_intent(token)
    assert recovered.ordinal == 1


@pytest.mark.parametrize("boundary", ["lost_ack", "no_result"])
def test_converged_collector_recovers_eligible_second_intent_exactly(
    p0_repository, mysql_engine, monkeypatch, boundary
):
    manifest, *_ = _halt(p0_repository, mysql_engine)
    before = _controls(mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    p0_repository.record_continuation(decision)
    assert p0_repository.register(manifest).units[0].control_state == "halted"
    assert _controls(mysql_engine) == before
    with _converged_test_roles(mysql_engine) as roles:
        collector = roles["collector"]
        token = "5" * 64
        if boundary == "no_result":
            _hide_intent_result(monkeypatch, collector)
            engine = collector
        else:
            engine = _commit_loss_engine(collector, "after_commit")
        try:
            recovered = _create_intent_without_approval(
                P0CampaignRepository(engine, token_factory=lambda: token), manifest
            )
        finally:
            if engine is not collector:
                engine.dispose()
        assert recovered.ordinal == 2
        assert recovered == p0_repository.inspect_intent(token)
        with collector.connect() as connection:
            assert (
                connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one()
                == 2
            )
            from sqlalchemy.exc import DBAPIError

            with pytest.raises(DBAPIError) as denied:
                connection.exec_driver_sql(
                    "CALL evaluate_p0_execution_intent(REPEAT('a',64),'x',1,REPEAT('b',64),REPEAT('c',64),'1',"
                    + BINDING_SQL
                    + ",UTC_TIMESTAMP(6),0)"
                )
            assert denied.value.orig.args[0] == 1370


def test_before_commit_loss_cannot_retry_as_a_later_unit(p0_repository, mysql_engine):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    original_time = _database_now(mysql_engine).replace(tzinfo=timezone.utc) + timedelta(minutes=2)

    def advance_after_rollback(_seconds):
        # Another worker legitimately consumes unit 1 after our transaction
        # rolled back. Our original invocation must not become unit 2 authority.
        intent = _create_intent(p0_repository, manifest)
        with mysql_engine.begin() as connection:
            unit, attempt, _, _ = _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                source_run_id=intent.intent_token,
                omit_package=True,
                include_input=False,
            )
        _attach_exact_source(
            p0_repository,
            manifest,
            intent.intent_token,
            smartbi_unit_id=unit,
            smartbi_attempt_id=attempt,
            smartbi_package_id=None,
        )
        p0_repository.record_continuation(_renewal(mysql_engine, manifest))

    _record_initial_approval(mysql_engine, manifest)
    loss = _commit_loss_engine(mysql_engine, "before_commit")
    try:
        with pytest.raises((P0CampaignStoppedError, P0CampaignIntegrityError)):
            _create_intent_without_approval(
                P0CampaignRepository(
                    loss,
                    token_factory=lambda: "4" * 64,
                    sleeper=advance_after_rollback,
                    clock=lambda: original_time,
                ),
                manifest,
            )
    finally:
        loss.dispose()
    assert p0_repository.inspect_intent("4" * 64) is None
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 1
        )


def test_missing_result_before_commit_loss_cannot_retry_as_a_later_unit(
    p0_repository, mysql_engine, monkeypatch
):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    original_time = _database_now(mysql_engine).replace(tzinfo=timezone.utc) + timedelta(minutes=2)

    def advance_after_rollback():
        intent = _create_intent(p0_repository, manifest)
        with mysql_engine.begin() as connection:
            unit, attempt, _, _ = _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                source_run_id=intent.intent_token,
                omit_package=True,
                include_input=False,
            )
        _attach_exact_source(
            p0_repository,
            manifest,
            intent.intent_token,
            smartbi_unit_id=unit,
            smartbi_attempt_id=attempt,
            smartbi_package_id=None,
        )
        p0_repository.record_continuation(_renewal(mysql_engine, manifest))

    _hide_intent_result(
        monkeypatch,
        mysql_engine,
        advance_after_rollback,
        boundary="before_commit",
    )
    with pytest.raises((P0CampaignStoppedError, P0CampaignIntegrityError)):
        _create_intent(
            P0CampaignRepository(
                mysql_engine,
                token_factory=lambda: "4" * 64,
                clock=lambda: original_time,
            ),
            manifest,
        )

    assert p0_repository.inspect_intent("4" * 64) is None
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 1
        )


def test_no_result_retry_of_existing_intent_retains_original_tuple(
    p0_repository, mysql_engine, monkeypatch
):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    existing = _create_intent(p0_repository, manifest)
    _hide_intent_result(monkeypatch, mysql_engine)
    recovered = _create_intent(
        P0CampaignRepository(mysql_engine, token_factory=lambda: "3" * 64), manifest
    )
    assert recovered == existing
    assert p0_repository.inspect_intent("3" * 64) is None


def test_register_waits_for_source_before_any_campaign_lock(p0_repository, mysql_engine):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    attempting = Event()
    worker_done = Event()

    def observe(conn, cursor, statement, parameters, context, many):
        if statement.startswith("CALL reconcile_p0_registration_evidence"):
            attempting.set()

    def observe_old_order(conn, cursor, statement, parameters, context, many):
        if statement.startswith("SELECT contract_version") and "FOR UPDATE" in statement:
            attempting.set()

    event.listen(mysql_engine, "before_cursor_execute", observe)
    event.listen(mysql_engine, "after_cursor_execute", observe_old_order)
    holder = mysql_engine.connect()
    holder.exec_driver_sql(
        "SELECT unit_id FROM smartbi_extraction_unit ORDER BY source_resource_id,institution_id,business_date LIMIT 1 FOR UPDATE"
    ).all()
    holder.exec_driver_sql("SELECT ordinal FROM p0_campaign_unit ORDER BY ordinal FOR UPDATE").all()

    def register():
        return p0_repository.register(manifest)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(register)
            try:
                assert attempting.wait(10)
                # Registration waiting on our earlier-tier locks cannot own an
                # exclusive campaign lock. Old campaign-first code fails NOWAIT.
                holder.exec_driver_sql("SELECT campaign_id FROM p0_campaign FOR SHARE NOWAIT").all()
                worker_done.set()
            finally:
                holder.commit()
            assert pending.result(20).campaign_id == manifest.campaign_id
    finally:
        holder.close()
        event.remove(mysql_engine, "before_cursor_execute", observe)
        event.remove(mysql_engine, "after_cursor_execute", observe_old_order)
    assert worker_done.is_set()


@pytest.mark.parametrize(
    "bad",
    [
        "foreign",
        "duplicate_attempt",
        "unknown",
        "generation",
        "counts",
        "hash",
        "identity",
        "input_hash",
        "dangling_input",
        "multiple_input",
        "cli",
        "controls",
    ],
)
def test_register_rejects_unsafe_or_contradictory_restart_chain(p0_repository, mysql_engine, bad):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        _, attempt, package, _ = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id="9" * 64 if bad == "foreign" else intent.intent_token,
            duplicate_attempt=bad == "duplicate_attempt",
            wrong_input_hash=bad == "input_hash",
            package_count=None if bad == "counts" else 7,
        )
        if bad == "unknown":
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown' WHERE attempt_id=%s",
                (attempt,),
            )
        elif bad == "generation":
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET source_effect_generation=2 WHERE attempt_id=%s",
                (attempt,),
            )
        elif bad == "hash":
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET package_candidate_sha256=%s WHERE attempt_id=%s",
                (b"x" * 32, attempt),
            )
        elif bad == "identity":
            connection.exec_driver_sql(
                "UPDATE smartbi_package SET relative_identity='wrong/package' WHERE package_id=%s",
                (package,),
            )
        elif bad == "dangling_input":
            connection.exec_driver_sql(
                "UPDATE ingestion_attempt SET committed_input_version_id=NULL"
            )
        elif bad == "multiple_input":
            connection.exec_driver_sql(
                "INSERT INTO input_version SELECT %s,batch_id,run_id,attempt_number,raw_sha256,schema_version,parser_version,dedup_version,accepted_content_sha256,raw_count,parsed_count,accepted_count,duplicate_count,conflict_count,quarantined_count,committed_at_utc FROM input_version",
                (b"j" * 32,),
            )
        elif bad == "cli":
            connection.exec_driver_sql("UPDATE p0_execution_intent SET source_alias='bad.alias'")
        elif bad == "controls":
            connection.exec_driver_sql("UPDATE p0_execution_intent SET institution_id='foreign'")
    before = _controls(mysql_engine)
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.register(manifest)
    assert _controls(mysql_engine) == before
