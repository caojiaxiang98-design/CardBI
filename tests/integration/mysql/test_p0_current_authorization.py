"""Slice-1 regressions: current authorization, immutable chronology, constrained roles."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import secrets
import subprocess
from threading import Barrier, Event
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from cardbi.connector.smartbi.ledger import (
    AttemptIdentity,
    AttemptKind,
    AttemptOutcome,
    ExtractionLedgerService,
    Lease,
    PackageConflictError,
    UnitIdentity,
    _ExtractionLedgerRepository,
)
from cardbi.connector.smartbi.command import SmartBiCommand, SmartBiCommandIdentity
from cardbi.connector.smartbi.launch import LaunchIdentity
from cardbi.connector.smartbi.runner import SmartBiProcessRunner
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)
from cardbi.p0.contract import P0CampaignManifest, build_round3_manifest
from cardbi.p0.repository import (
    P0CampaignIntegrityError,
    P0CampaignRepository,
    P0CampaignStoppedError,
    P0ContinuationDecision,
    P0EvidenceState,
)
from cardbi.reporting.schema_inventory import PUBLISHED_VIEWS_09, REPORT_ROUTINES_09
from tests.integration.mysql.test_p0_campaign import (
    CLI_ARTIFACT_SHA256,
    CLI_VERSION,
    _attach_exact_source,
    _commit_loss_engine,
    _database_now,
    _insert_matching_round2_and_input_evidence,
)


from tests.integration.mysql.p0_capability_fixtures import (
    BINDING,
    BINDING_SQL,
    APPROVAL_BINDING_SQL,
)

pytestmark = pytest.mark.integration


def _approve_binding(engine, manifest, binding, *, version="future release 2077+vendor"):
    arguments = (
        "a" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "e" * 64,
        "f" * 64,
        CLI_ARTIFACT_SHA256,
        version,
        *binding.mapping().values(),
        "synthetic-operator",
        _database_now(engine),
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CALL record_p0_managed_node_approval(" + ",".join(["%s"] * len(arguments)) + ")",
            arguments,
        ).close()


def test_revision10_zero_effect_rebind_rotates_token_and_accepts_opaque_version(
    p0_repository, mysql_engine
):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    original = _create_intent(p0_repository, manifest)
    binding = replace(BINDING, capability_profile_sha256="d" * 64)
    _approve_binding(mysql_engine, manifest, binding)
    rebound = p0_repository.rebind_intent(
        manifest.campaign_id,
        manifest.manifest_sha256,
        intent_token=original.intent_token,
        cli_artifact_sha256=CLI_ARTIFACT_SHA256,
        cli_version="future release 2077+vendor",
        managed_binding=binding,
    )
    assert rebound.intent_token != original.intent_token
    assert p0_repository.inspect_intent(original.intent_token) is None
    assert rebound.managed_binding == binding
    assert rebound.cli_version == "future release 2077+vendor"
    with mysql_engine.begin() as connection:
        assert (
            connection.exec_driver_sql(
                "CALL validate_p0_source_start(%s,1,%s)",
                (manifest.campaign_id, original.intent_token),
            ).scalar_one()
            == 0
        )
        assert (
            connection.exec_driver_sql(
                "CALL validate_p0_source_start(%s,1,%s)",
                (manifest.campaign_id, rebound.intent_token),
            ).scalar_one()
            == 1
        )
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt"
            ).scalar_one()
            == 0
        )


def test_revision10_any_recorded_attempt_forbids_rebind(p0_repository, mysql_engine):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    original = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id=original.intent_token,
            omit_package=True,
            include_input=False,
        )
    binding = replace(BINDING, capability_profile_sha256="d" * 64)
    _approve_binding(mysql_engine, manifest, binding)
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.rebind_intent(
            manifest.campaign_id,
            manifest.manifest_sha256,
            intent_token=original.intent_token,
            cli_artifact_sha256=CLI_ARTIFACT_SHA256,
            cli_version="future release 2077+vendor",
            managed_binding=binding,
        )
    assert p0_repository.inspect_intent(original.intent_token) == original


def test_revision10_paused_worker_is_fenced_after_operator_rebind(p0_repository, mysql_engine):
    """A checks authority, pauses; EXECUTE-only operator binds B; only B launches."""
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    original = _create_intent(p0_repository, manifest)
    binding = replace(BINDING, capability_profile_sha256="d" * 64)
    checked, resume = Event(), Event()
    with _converged_test_roles(mysql_engine) as roles:
        ledger, lease = _p0_source_lease(roles["collector"], manifest)

        def stale_worker():
            with roles["collector"].begin() as connection:
                assert (
                    connection.exec_driver_sql(
                        "CALL validate_p0_source_start(%s,1,%s)",
                        (manifest.campaign_id, original.intent_token),
                    ).scalar_one()
                    == 1
                )
            checked.set()
            assert resume.wait(15)
            return ledger.start_attempt(
                lease,
                AttemptIdentity(
                    "stale-rebind-worker", original.intent_token, 1, 1, AttemptKind.SOURCE
                ),
                datetime.now(timezone.utc),
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(stale_worker)
            assert checked.wait(10)
            try:
                _approve_binding(roles["operator"], manifest, binding)
                # This principal must remain EXECUTE-only, including postcommit
                # result inspection and unknown-commit recovery.
                operator = P0CampaignRepository(
                    roles["operator"],
                    clock=lambda: _database_now(mysql_engine).replace(tzinfo=timezone.utc),
                )
                rebound = operator.rebind_intent(
                    manifest.campaign_id,
                    manifest.manifest_sha256,
                    intent_token=original.intent_token,
                    cli_artifact_sha256=CLI_ARTIFACT_SHA256,
                    cli_version="future release 2077+vendor",
                    managed_binding=binding,
                )
                with roles["operator"].connect() as connection:
                    with pytest.raises(DBAPIError):
                        connection.exec_driver_sql("SELECT * FROM p0_execution_intent").all()
            finally:
                resume.set()
            with pytest.raises(PackageConflictError):
                future.result(timeout=15)
        now = datetime.now(timezone.utc)
        attempt = ledger.start_attempt(
            lease,
            AttemptIdentity("rebound-worker", rebound.intent_token, 1, 1, AttemptKind.SOURCE),
            now,
        )
        generation = ledger.mark_source_effect_active(lease, attempt, now)
        # Fault-inject a cached A identity at the independent launch boundary.
        # Ordinary code cannot create it: the locked start gate already refused A.
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET source_run_id=%s WHERE attempt_id=%s",
                (original.intent_token, attempt),
            )
        with pytest.raises(PackageConflictError):
            with ledger.source_launch_guard(lease, attempt, generation, lambda: now):
                pytest.fail("stale A identity reached child-create boundary")
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET source_run_id=%s WHERE attempt_id=%s",
                (rebound.intent_token, attempt),
            )
        with ledger.source_launch_guard(lease, attempt, generation, lambda: now) as record:
            record(LaunchIdentity("b" * 32, 23456))
        # An attempt now exists: rebind cannot rotate away an authorized launch.
        with pytest.raises(P0CampaignIntegrityError):
            operator.rebind_intent(
                manifest.campaign_id,
                manifest.manifest_sha256,
                intent_token=rebound.intent_token,
                cli_artifact_sha256=CLI_ARTIFACT_SHA256,
                cli_version="future release 2077+vendor",
                managed_binding=binding,
            )
        with mysql_engine.connect() as connection:
            assert connection.exec_driver_sql(
                "SELECT source_run_id,source_launch_id FROM smartbi_extraction_attempt"
            ).all() == [(rebound.intent_token, "b" * 32)]


@pytest.mark.parametrize(
    "column",
    ["capability_profile_sha256", "profile_root_identity_sha256", "profile_root_acl_sha256"],
)
def test_revision10_direct_intent_binding_mismatch_is_rejected(column, p0_repository, mysql_engine):
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    _approve_initial(mysql_engine, manifest)
    binding = replace(BINDING, **{column: "d" * 64})
    arguments = (
        "9" * 64,
        manifest.campaign_id,
        1,
        manifest.manifest_sha256,
        CLI_ARTIFACT_SHA256,
        CLI_VERSION,
        *binding.mapping().values(),
        _database_now(mysql_engine),
    )
    with pytest.raises(DBAPIError):
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql(
                "CALL create_p0_execution_intent(" + ",".join(["%s"] * len(arguments)) + ")",
                arguments,
            ).close()
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 0
        )


@pytest.fixture
def p0_repository(mysql_engine: Engine, migrated_schema: None):
    """Dispose intent children before their immutable approval parents."""
    yield P0CampaignRepository(mysql_engine)
    from tests.integration.mysql.test_p0_campaign import _delete_p0_evidence

    with mysql_engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM p0_execution_intent")
        _delete_p0_evidence(connection)


def _approve_initial(engine: Engine, manifest: P0CampaignManifest) -> None:
    with engine.begin() as connection:
        if connection.exec_driver_sql(
            "SELECT COUNT(*) FROM p0_managed_node_approval WHERE campaign_id=%s",
            (manifest.campaign_id,),
        ).scalar_one():
            return
        connection.exec_driver_sql(
            "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
            + APPROVAL_BINDING_SQL
            + ",%s,%s)",
            (
                "6" * 64,
                manifest.campaign_id,
                manifest.manifest_sha256,
                "7" * 64,
                "8" * 64,
                "ops.user",
                _database_now(engine),
            ),
        ).close()


def _record_initial_approval(engine: Engine, manifest: P0CampaignManifest) -> None:
    """Use the operator-only routine without granting direct approval-table reads."""
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
            + APPROVAL_BINDING_SQL
            + ",%s,%s)",
            (
                "6" * 64,
                manifest.campaign_id,
                manifest.manifest_sha256,
                "7" * 64,
                "8" * 64,
                "ops.user",
                _database_now(engine),
            ),
        ).close()


def _create_intent(repository: P0CampaignRepository, manifest: P0CampaignManifest):
    _approve_initial(repository._engine, manifest)
    return _create_intent_without_approval(repository, manifest)


def _create_intent_without_approval(repository: P0CampaignRepository, manifest: P0CampaignManifest):
    return repository.create_intent(
        manifest.campaign_id,
        manifest.manifest_sha256,
        cli_artifact_sha256=CLI_ARTIFACT_SHA256,
        cli_version=CLI_VERSION,
        managed_binding=BINDING,
    )


def _call_intent(
    connection: Connection,
    manifest: P0CampaignManifest,
    *,
    ordinal: int = 1,
    token: str = "9" * 64,
) -> str:
    result = connection.exec_driver_sql(
        "CALL create_p0_execution_intent(%s,%s,%s,%s,%s,%s," + BINDING_SQL + ",%s)",
        (
            token,
            manifest.campaign_id,
            ordinal,
            manifest.manifest_sha256,
            CLI_ARTIFACT_SHA256,
            CLI_VERSION,
            datetime.now(timezone.utc).replace(tzinfo=None),
        ),
    )
    outcome = str(result.mappings().one()["outcome"])
    result.close()
    return outcome


def _call_decision(connection: Connection, decision: P0ContinuationDecision) -> None:
    connection.exec_driver_sql(
        "CALL record_p0_continuation(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            decision.continuation_token,
            decision.campaign_id,
            decision.manifest_sha256,
            decision.affected_ordinal,
            decision.target_ordinal,
            decision.actor,
            decision.classified_cause,
            decision.evidence_sha256,
            decision.scope_assessment,
            decision.renewed_readiness_sha256,
            decision.approval_token,
            decision.created_at_utc.replace(tzinfo=None),
        ),
    ).close()


def _approval_call(
    manifest: P0CampaignManifest,
    *,
    approval_token: str,
    attestation_sha256: str,
    readiness_sha256: str,
    created_at: datetime,
    cli_artifact_sha256: str = CLI_ARTIFACT_SHA256,
    cli_version: str = CLI_VERSION,
    managed_binding=BINDING,
    actor: str = "ops.user",
) -> tuple[str, tuple]:
    """One coherent V2 approval payload for restart and supersession fixtures."""
    arguments = (
        approval_token,
        manifest.campaign_id,
        manifest.manifest_sha256,
        attestation_sha256,
        readiness_sha256,
        cli_artifact_sha256,
        cli_version,
        *managed_binding.mapping().values(),
        actor,
        created_at,
    )
    return "CALL record_p0_managed_node_approval(" + ",".join(["%s"] * 15) + ")", arguments


def _renewal(
    engine: Engine,
    manifest: P0CampaignManifest,
    *,
    cli_artifact_sha256: str = CLI_ARTIFACT_SHA256,
    cli_version: str = CLI_VERSION,
    managed_binding=BINDING,
) -> P0ContinuationDecision:
    with engine.begin() as connection:
        connection.exec_driver_sql(
            *_approval_call(
                manifest,
                approval_token="a" * 64,
                attestation_sha256="b" * 64,
                readiness_sha256="c" * 64,
                created_at=_database_now(engine),
                cli_artifact_sha256=cli_artifact_sha256,
                cli_version=cli_version,
                managed_binding=managed_binding,
            ),
        ).close()
    return P0ContinuationDecision(
        continuation_token="d" * 64,
        campaign_id=manifest.campaign_id,
        manifest_sha256=manifest.manifest_sha256,
        affected_ordinal=1,
        target_ordinal=2,
        actor="ops.user",
        classified_cause="incomplete_extraction",
        evidence_sha256="e" * 64,
        scope_assessment="unit_local",
        renewed_readiness_sha256="c" * 64,
        approval_token="a" * 64,
        created_at_utc=_database_now(engine).replace(tzinfo=timezone.utc),
    )


def _halt(repository: P0CampaignRepository, engine: Engine, *, package: bool = False):
    manifest = build_round3_manifest()
    repository.register(manifest)
    intent = _create_intent(repository, manifest)
    with engine.begin() as connection:
        unit, attempt, raw, input_id = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id=intent.intent_token,
            omit_package=not package,
            include_input=package,
        )
    _attach_exact_source(
        repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=unit,
        smartbi_attempt_id=attempt,
        smartbi_package_id=raw,
    )
    return manifest, intent, unit, attempt, raw, input_id


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "READ COMMITTED"])
def test_round2_winner_is_visible_after_source_lock_with_old_snapshot(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    isolation: str,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    # Round 2 holds the identity and uncommitted attempt before P0 snapshots.
    holder = mysql_engine.connect()
    _insert_matching_round2_and_input_evidence(
        holder, manifest, omit_package=True, include_input=False
    )
    snapshot_read = Event()

    def p0() -> str:
        with mysql_engine.connect().execution_options(isolation_level=isolation) as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM smartbi_extraction_attempt"
                ).scalar_one()
                == 0
            )
            snapshot_read.set()
            outcome = _call_intent(connection, manifest)
            connection.commit()
            return outcome

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(p0)
            assert snapshot_read.wait(10)
            try:
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.3)
            finally:
                holder.commit()
            assert future.result(timeout=15) == "stopped"
        with mysql_engine.connect() as connection:
            assert (
                connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one()
                == 0
            )
            assert (
                connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM smartbi_extraction_attempt"
                ).scalar_one()
                == 1
            )
    finally:
        holder.rollback()
        holder.close()


def test_p0_winner_blocks_round2_even_when_round2_already_has_an_old_snapshot(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    identity = manifest.units[0].batch_identity
    engine = create_engine(mysql_engine.url, poolclass=NullPool, isolation_level="REPEATABLE READ")
    ledger = _ExtractionLedgerRepository(engine, initial_checkpoint_date=date(2026, 7, 31))
    now = datetime.now(timezone.utc)
    lease = ledger.acquire_unit(
        UnitIdentity(identity.source_resource_id, identity.institution_id, identity.business_date),
        "race",
        timedelta(minutes=5),
        now,
    )
    assert lease is not None
    snapshotted, release = Event(), Event()

    def old_snapshot(connection: Connection) -> None:
        connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent")
        snapshotted.set()
        assert release.wait(15)

    event.listen(engine, "begin", old_snapshot)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                ledger.start_attempt,
                lease,
                AttemptIdentity("unrelated-attempt", "unrelated-run", 1, 1, AttemptKind.SOURCE),
                now,
            )
            assert snapshotted.wait(10)
            try:
                intent = _create_intent(p0_repository, manifest)
            finally:
                release.set()
            with pytest.raises(PackageConflictError):
                future.result(timeout=15)
        # An exactly bound Round 2 start is still supported.
        event.remove(engine, "begin", old_snapshot)
        ledger.start_attempt(
            lease,
            AttemptIdentity("exact-attempt", intent.intent_token, 1, 1, AttemptKind.SOURCE),
            now,
        )
    finally:
        release.set()
        engine.dispose()


@pytest.mark.parametrize("kind", ["approval", "continuation"])
def test_audit_exact_retry_uses_current_token_after_old_rr_snapshot(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    kind: str,
) -> None:
    manifest, *_ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    with mysql_engine.connect().execution_options(isolation_level="REPEATABLE READ") as old:
        table = "p0_managed_node_approval" if kind == "approval" else "p0_continuation_audit"
        old.exec_driver_sql(f"SELECT COUNT(*) FROM {table}")
        if kind == "approval":
            params = (
                "f" * 64,
                manifest.campaign_id,
                manifest.manifest_sha256,
                "1" * 64,
                "c" * 64,
                "ops.user",
                _database_now(mysql_engine),
            )
            with mysql_engine.begin() as connection:
                connection.exec_driver_sql(
                    "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                    + APPROVAL_BINDING_SQL
                    + ",%s,%s)",
                    params,
                ).close()
            old.exec_driver_sql(
                "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                + APPROVAL_BINDING_SQL
                + ",%s,%s)",
                params,
            ).close()
            with pytest.raises(DBAPIError):
                old.exec_driver_sql(
                    "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                    + APPROVAL_BINDING_SQL
                    + ",%s,%s)",
                    (*params[:5], "other.ops", params[-1]),
                ).close()
        else:
            assert p0_repository.record_continuation(decision) == decision
            _call_decision(old, decision)
            with pytest.raises(DBAPIError):
                _call_decision(old, replace(decision, actor="other.ops"))
        old.rollback()


def test_public_concurrent_continuation_exact_retries_with_old_snapshots(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest, *_ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    engine = create_engine(mysql_engine.url, poolclass=NullPool, isolation_level="REPEATABLE READ")
    barrier = Barrier(2)

    def begin(connection: Connection) -> None:
        connection.exec_driver_sql("SELECT COUNT(*) FROM p0_continuation_audit")
        barrier.wait(timeout=15)

    event.listen(engine, "begin", begin)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = tuple(
                pool.map(
                    lambda _: P0CampaignRepository(engine).record_continuation(decision), range(2)
                )
            )
        assert outcomes == (decision, decision)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "unsafe",
    [
        "unknown",
        "active",
        "launched",
        "multiple",
        "mismatched",
        "resolved",
        "target",
        "history",
        "generation",
    ],
)
def test_continuation_rechecks_authoritative_chain_in_old_snapshot(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    unsafe: str,
) -> None:
    manifest, intent, unit, attempt, *_ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    with mysql_engine.connect().execution_options(isolation_level="REPEATABLE READ") as old:
        old.exec_driver_sql("SELECT COUNT(*) FROM smartbi_extraction_attempt")
        with mysql_engine.begin() as connection:
            if unsafe in {"unknown", "active", "launched"}:
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_effect_state=:state,"
                        "source_launch_id='synthetic-launch',source_launch_pid=17,"
                        "source_launched_at_utc=UTC_TIMESTAMP(6) WHERE attempt_id=:attempt"
                    ),
                    {"state": unsafe, "attempt": attempt},
                )
            elif unsafe == "mismatched":
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_run_id='foreign-run' WHERE attempt_id=:attempt"
                    ),
                    {"attempt": attempt},
                )
            elif unsafe == "resolved":
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_effect_unknown_at_utc=UTC_TIMESTAMP(6),source_effect_resolution='process_absence_verified',source_effect_resolved_at_utc=UTC_TIMESTAMP(6) WHERE attempt_id=:attempt"
                    ),
                    {"attempt": attempt},
                )
            elif unsafe == "multiple":
                connection.exec_driver_sql(
                    "INSERT INTO smartbi_extraction_attempt (unit_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind,fencing_token,status,started_at_utc) VALUES (%s,'second',%s,1,1,'source',1,'failed',UTC_TIMESTAMP(6))",
                    (unit, intent.intent_token),
                )
            elif unsafe == "generation":
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_effect_generation=2 WHERE attempt_id=:attempt"
                    ),
                    {"attempt": attempt},
                )
            elif unsafe == "history":
                connection.exec_driver_sql(
                    "INSERT INTO smartbi_source_effect_resolution "
                    "(attempt_id,unit_id,source_effect_generation,source_resource_id,institution_id,"
                    "business_date,operator_identity,database_actor,evidence_reference,evidence_sha256,"
                    "observed_at_utc,reason,created_at_utc) "
                    "SELECT %s,unit_id,1,source_resource_id,institution_id,business_date,'ops.user',"
                    "CURRENT_USER(),'urn:cardbi:process-absence:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',REPEAT('a',64),UTC_TIMESTAMP(6),"
                    "'process_absence_verified',UTC_TIMESTAMP(6) FROM smartbi_extraction_unit WHERE unit_id=%s",
                    (attempt, unit),
                )
            else:
                target = SimpleNamespace(units=(manifest.units[1],))
                _insert_matching_round2_and_input_evidence(
                    connection, target, omit_package=True, include_input=False
                )
        with pytest.raises(DBAPIError):
            _call_decision(old, decision)
        old.rollback()
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_continuation_audit").scalar_one()
            == 0
        )


@pytest.mark.parametrize("unsafe", ["unknown", "multiple", "mismatched", "resolved"])
def test_intent_rechecks_affected_chain_after_continuation(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    unsafe: str,
) -> None:
    manifest, intent, unit, attempt, *_ = _halt(p0_repository, mysql_engine)
    p0_repository.record_continuation(_renewal(mysql_engine, manifest))
    with mysql_engine.connect().execution_options(isolation_level="REPEATABLE READ") as old:
        old.exec_driver_sql("SELECT COUNT(*) FROM smartbi_extraction_attempt")
        with mysql_engine.begin() as connection:
            if unsafe == "multiple":
                connection.exec_driver_sql(
                    "INSERT INTO smartbi_extraction_attempt (unit_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind,fencing_token,status,started_at_utc) VALUES (%s,'second',%s,1,1,'source',1,'failed',UTC_TIMESTAMP(6))",
                    (unit, intent.intent_token),
                )
            elif unsafe == "mismatched":
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_run_id='foreign' WHERE attempt_id=:attempt"
                    ),
                    {"attempt": attempt},
                )
            elif unsafe == "resolved":
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_effect_unknown_at_utc=UTC_TIMESTAMP(6),source_effect_resolution='process_absence_verified',source_effect_resolved_at_utc=UTC_TIMESTAMP(6) WHERE attempt_id=:attempt"
                    ),
                    {"attempt": attempt},
                )
            else:
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown' WHERE attempt_id=:attempt"
                    ),
                    {"attempt": attempt},
                )
        assert _call_intent(old, manifest, ordinal=2) == "stopped"
        old.commit()
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 1
        )


def test_exact_source_replay_preserves_halt_and_later_continuation(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest, intent, unit, attempt, raw, _ = _halt(p0_repository, mysql_engine)

    def stamp():
        with mysql_engine.connect() as connection:
            return connection.exec_driver_sql(
                "SELECT updated_at_utc FROM p0_campaign_unit WHERE ordinal=1"
            ).scalar_one()

    halted = stamp()
    p0_repository.record_continuation(_renewal(mysql_engine, manifest))
    for supplied in (datetime(2000, 1, 1), datetime(2099, 1, 1), None):
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql(
                "CALL attach_p0_source_evidence(%s,1,%s,%s,%s,%s,NULL,%s,%s,NULL,NULL,NULL,NULL,"
                + BINDING_SQL
                + ",%s)",
                (
                    manifest.campaign_id,
                    manifest.manifest_sha256,
                    intent.intent_token,
                    unit,
                    attempt,
                    CLI_ARTIFACT_SHA256,
                    CLI_VERSION,
                    supplied,
                ),
            ).close()
        assert stamp() == halted
    assert _create_intent(p0_repository, manifest).ordinal == 2


@pytest.mark.parametrize("boundary", ["continuation", "intent"])
def test_all_earlier_chains_are_checked_not_only_the_latest_halt(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    boundary: str,
) -> None:
    manifest, _, _, first_attempt, *_ = _halt(p0_repository, mysql_engine)
    p0_repository.record_continuation(_renewal(mysql_engine, manifest))
    second = _create_intent(p0_repository, manifest)
    assert second.ordinal == 2
    with mysql_engine.begin() as connection:
        second_unit, second_attempt, _, _ = _insert_matching_round2_and_input_evidence(
            connection,
            SimpleNamespace(units=(manifest.units[1],)),
            source_run_id=second.intent_token,
            omit_package=True,
            include_input=False,
        )
    p0_repository.attach_source_evidence(
        manifest.campaign_id,
        2,
        manifest.manifest_sha256,
        intent_token=second.intent_token,
        smartbi_unit_id=second_unit,
        smartbi_attempt_id=second_attempt,
        smartbi_package_id=None,
        cli_artifact_sha256=CLI_ARTIFACT_SHA256,
        cli_version=CLI_VERSION,
        managed_binding=BINDING,
        cli_row_count=None,
        cli_total_rows=None,
        parsed_row_count=None,
        manifest_raw_row_count=None,
    )
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
            + APPROVAL_BINDING_SQL
            + ",%s,%s)",
            (
                "3" * 64,
                manifest.campaign_id,
                manifest.manifest_sha256,
                "1" * 64,
                "2" * 64,
                "ops.user",
                _database_now(mysql_engine),
            ),
        ).close()
    decision = P0ContinuationDecision(
        continuation_token="4" * 64,
        campaign_id=manifest.campaign_id,
        manifest_sha256=manifest.manifest_sha256,
        affected_ordinal=2,
        target_ordinal=3,
        actor="ops.user",
        classified_cause="incomplete_extraction",
        evidence_sha256="e" * 64,
        scope_assessment="unit_local",
        renewed_readiness_sha256="2" * 64,
        approval_token="3" * 64,
        created_at_utc=_database_now(mysql_engine).replace(tzinfo=timezone.utc),
    )
    if boundary == "intent":
        p0_repository.record_continuation(decision)
    with mysql_engine.connect().execution_options(isolation_level="REPEATABLE READ") as old:
        old.exec_driver_sql("SELECT COUNT(*) FROM smartbi_extraction_attempt")
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown' "
                "WHERE attempt_id=%s",
                (first_attempt,),
            )
        if boundary == "continuation":
            with pytest.raises(DBAPIError):
                _call_decision(old, decision)
        else:
            assert _call_intent(old, manifest, ordinal=3) == "stopped"
        old.rollback()
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 2
        )
        assert connection.exec_driver_sql(
            "SELECT COUNT(*) FROM p0_continuation_audit"
        ).scalar_one() == (1 if boundary == "continuation" else 2)


def test_intent_rejects_mismatched_complete_input_chain_in_old_snapshot(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest, _, _, _, _, input_id = _halt(p0_repository, mysql_engine, package=True)
    assert input_id is not None
    p0_repository.attach_input_evidence(
        manifest.campaign_id, 1, manifest.manifest_sha256, input_id.hex()
    )
    with mysql_engine.connect().execution_options(isolation_level="REPEATABLE READ") as old:
        old.exec_driver_sql("SELECT raw_sha256 FROM input_version")
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql("UPDATE input_version SET raw_sha256=%s", (b"x" * 32,))
        assert _call_intent(old, manifest, ordinal=2) == "stopped"
        old.commit()


def test_source_and_input_replays_preserve_complete_input_and_database_time(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest, intent, unit, attempt, raw, input_id = _halt(
        p0_repository, mysql_engine, package=True
    )
    assert input_id is not None
    with mysql_engine.connect() as connection:
        halt = connection.exec_driver_sql(
            "SELECT updated_at_utc FROM p0_campaign_unit WHERE ordinal=1"
        ).scalar_one()
        assert abs((_database_now(mysql_engine) - halt).total_seconds()) < 10
    p0_repository.attach_input_evidence(
        manifest.campaign_id, 1, manifest.manifest_sha256, input_id.hex()
    )
    with mysql_engine.connect() as connection:
        before = connection.exec_driver_sql(
            "SELECT control_state,input_version_id,updated_at_utc FROM p0_campaign_unit WHERE ordinal=1"
        ).one()
    replay = _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=unit,
        smartbi_attempt_id=attempt,
        smartbi_package_id=raw,
    )
    assert replay.state is P0EvidenceState.INPUT_COMMITTED
    p0_repository.attach_input_evidence(
        manifest.campaign_id, 1, manifest.manifest_sha256, input_id.hex()
    )
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT control_state,input_version_id,updated_at_utc FROM p0_campaign_unit WHERE ordinal=1"
            ).one()
            == before
        )


def test_first_halt_and_package_extension_use_server_chronology(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        unit, attempt, _, _ = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id=intent.intent_token,
            omit_package=True,
            include_input=False,
        )
    before = _database_now(mysql_engine)
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "CALL attach_p0_source_evidence(%s,1,%s,%s,%s,%s,NULL,%s,%s,NULL,NULL,NULL,NULL,"
            + BINDING_SQL
            + ",%s)",
            (
                manifest.campaign_id,
                manifest.manifest_sha256,
                intent.intent_token,
                unit,
                attempt,
                CLI_ARTIFACT_SHA256,
                CLI_VERSION,
                datetime(2000, 1, 1),
            ),
        ).close()
    with mysql_engine.connect() as connection:
        halt = connection.exec_driver_sql(
            "SELECT updated_at_utc FROM p0_campaign_unit WHERE ordinal=1"
        ).scalar_one()
    assert before <= halt <= _database_now(mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    p0_repository.record_continuation(decision)
    relative = f"card_order2.v1/{manifest.units[0].batch_identity.institution_id}/2026-08-01/{intent.intent_token}"
    with mysql_engine.begin() as connection:
        raw = connection.exec_driver_sql(
            "INSERT INTO smartbi_package (unit_id,attempt_id,relative_identity,package_sha256,verified_at_utc,confirmed_at_utc,cli_row_count,cli_total_rows,parsed_row_count,manifest_raw_row_count) VALUES (%s,%s,%s,%s,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),7,7,7,7)",
            (unit, attempt, relative, b"p" * 32),
        ).lastrowid
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET package_candidate_identity=%s,package_candidate_sha256=%s WHERE attempt_id=%s",
            (relative, b"p" * 32, attempt),
        )
    _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=unit,
        smartbi_attempt_id=attempt,
        smartbi_package_id=raw,
    )
    with mysql_engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT updated_at_utc FROM p0_campaign_unit WHERE ordinal=1"
        ).scalar_one() > decision.created_at_utc.replace(tzinfo=None)
        assert _call_intent(connection, manifest, ordinal=2) == "stopped"
        connection.commit()
    # Audit fact replay remains possible; it cannot revive launch authorization.
    assert p0_repository.record_continuation(decision) == decision


def _test_admin_sql(sql: str, *, xml: bool = False) -> str:
    """Send only validated disposable test SQL over the CardBI container socket."""
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "cardbi-mysql-84",
            "sh",
            "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql --protocol=socket --user=root'
            + (" --xml" if xml else ""),
        ],
        input=sql,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        # SQL may include ephemeral test credentials; never echo server diagnostics.
        code = re.search(r"ERROR (\d+) .*? at line (\d+)", result.stderr)
        suffix = f" (MySQL {code[1]}, line {code[2]})" if code else ""
        raise RuntimeError("disposable test-role provisioning failed" + suffix)
    return result.stdout


def _installed_test_procedure(name: str) -> str:
    assert re.fullmatch(r"[a-z0-9_]+", name)
    tree = ElementTree.fromstring(
        _test_admin_sql(f"SHOW CREATE PROCEDURE cardbi_test.`{name}`;", xml=True)
    )
    field = tree.find(".//field[@name='Create Procedure']")
    assert field is not None and field.text is not None
    return field.text


def _installed_test_view(name: str) -> str:
    assert re.fullmatch(r"[a-z0-9_]+", name)
    tree = ElementTree.fromstring(
        _test_admin_sql(f"SHOW CREATE VIEW cardbi_test.`{name}`;", xml=True)
    )
    field = tree.find(".//field[@name='Create View']")
    assert field is not None and field.text is not None
    return field.text


def _historical_role_grants(sql: str, revision: str) -> str:
    if revision in {"20261008_08", "20261009_09"}:
        # Historical fixtures must not provision head10 procedures or columns.
        sql = ";".join(
            statement
            for statement in sql.split(";")
            if not any(
                marker in statement
                for marker in (
                    "PROCEDURE $CARD_BI_DEV_DATABASE.rebind_p0_execution_intent",
                    "PROCEDURE $CARD_BI_DEV_DATABASE.inspect_p0_rebound_intent",
                    "p0_routine_install_journal",
                    "GRANT UPDATE (intent_token,approval_token,readiness_sha256,attestation_version",
                )
            )
        )
    if revision == "20261008_08":
        sql = sql.split("# Revision 09 report boundary.", 1)[0]
        sql = ";".join(
            statement
            for statement in sql.split(";")
            if "$API_READ_ACCOUNT" not in statement
            and "$REPORT_DEFINER_ACCOUNT" not in statement
            and "assert_report_downgrade_safe" not in statement
        )
    return sql


@contextmanager
def _converged_test_roles(engine: Engine):
    """Exercise the actual grant program twice with fresh test-only principals."""
    assert (engine.url.host, engine.url.port, engine.url.database, engine.url.username) == (
        "127.0.0.1",
        3307,
        "cardbi_test",
        "cardbi_test",
    )
    roles = {
        role: f"cardbi_s1_{role}"
        for role in ("migration", "collector", "operator", "ingestion", "definer")
    }
    with engine.connect() as connection:
        revision = str(
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        )
    accounts = dict(roles)
    if revision in {"20261009_09", "20261013_10"}:
        accounts.update(
            api_read="cardbi_s1_api_read",
            report_definer="cardbi_s1_report_definer",
        )
    password = secrets.token_hex(32)
    root = Path(__file__).resolve().parents[3]
    program = (root / "docker/mysql/post-migration/02-cardbi-runtime-grants.sh").read_text(
        encoding="utf-8"
    )
    sql = program.split("<<SQL\n", 1)[1].rsplit("\nSQL", 1)[0]
    sql = _historical_role_grants(sql, revision)
    # The production program also restores broad rights on a separate auxiliary
    # test database. Those rights cannot be mapped onto the schema under test.
    sql = ";".join(
        statement
        for statement in sql.split(";")
        if not re.search(r"\bON\s+\$CARD_BI_TEST_DATABASE\.\*(?:\s|$)", statement)
    )
    sql = sql.replace("$CARD_BI_DEV_DATABASE", "cardbi_test")
    for variable, role in (
        ("MIGRATION_ACCOUNT", "migration"),
        ("INGESTION_ACCOUNT", "ingestion"),
        ("COLLECTOR_ACCOUNT", "collector"),
        ("OPERATOR_ACCOUNT", "operator"),
        ("P0_DEFINER_ACCOUNT", "definer"),
        ("API_READ_ACCOUNT", "api_read"),
        ("REPORT_DEFINER_ACCOUNT", "report_definer"),
    ):
        if role in accounts:
            sql = sql.replace(f"${variable}", accounts[role])
    sql = (
        sql.replace("$CARDBI_MYSQL_OPERATOR_PASSWORD", password)
        .replace("$CARDBI_MYSQL_API_READ_PASSWORD", password)
        .replace("FLUSH PRIVILEGES;", "")
    )
    assert "$" not in sql and "cardbi_dev" not in sql
    with engine.connect() as connection:
        names = (
            connection.exec_driver_sql(
                "SELECT routine_name FROM information_schema.routines WHERE routine_schema=DATABASE()"
            )
            .scalars()
            .all()
        )
        originals = [_installed_test_procedure(str(name)) for name in names]
        view_names = list(PUBLISHED_VIEWS_09) if revision in {"20261009_09", "20261013_10"} else []
        original_views = [_installed_test_view(name) for name in view_names]
    engines = {}
    try:
        _test_admin_sql(
            "\n".join(
                f"CREATE USER IF NOT EXISTS '{name}'@'%' IDENTIFIED BY '{password}';"
                f"ALTER USER '{name}'@'%' IDENTIFIED BY '{password}';"
                for name in accounts.values()
            )
        )
        definitions = "\n".join(
            f"DROP PROCEDURE IF EXISTS cardbi_test.`{name}`;\nDELIMITER //\n"
            + re.sub(
                r"\ACREATE DEFINER=`[^`]+`@`[^`]+`",
                (
                    f"CREATE DEFINER=`{accounts['report_definer']}`@`%`"
                    if name in REPORT_ROUTINES_09
                    else f"CREATE DEFINER=`{roles['definer']}`@`%`"
                ),
                definition,
                count=1,
            ).replace("PROCEDURE `", "PROCEDURE cardbi_test.`", 1)
            + "//\nDELIMITER ;"
            for name, definition in zip(names, originals, strict=True)
        )
        _test_admin_sql(definitions)
        if view_names:
            view_definitions = "USE cardbi_test;\n" + "\n".join(
                f"DROP VIEW IF EXISTS cardbi_test.`{name}`;\n"
                + re.sub(
                    r"DEFINER=`[^`]+`@`[^`]+`",
                    f"DEFINER=`{accounts['report_definer']}`@`%`",
                    definition,
                    count=1,
                )
                + ";"
                for name, definition in zip(view_names, original_views, strict=True)
            )
            _test_admin_sql(view_definitions)
        _test_admin_sql(sql)
        _test_admin_sql(sql)
        for role, name in roles.items():
            if role != "definer":
                engines[role] = create_engine(
                    engine.url.set(username=name, password=password), poolclass=NullPool
                )
        yield engines
    finally:
        for value in engines.values():
            value.dispose()
        _test_admin_sql(
            "\n".join(
                f"DROP PROCEDURE IF EXISTS cardbi_test.`{name}`;\nDELIMITER //\n"
                + definition.replace("PROCEDURE `", "PROCEDURE cardbi_test.`", 1)
                + "//\nDELIMITER ;"
                for name, definition in zip(names, originals, strict=True)
            )
        )
        if view_names:
            _test_admin_sql(
                "USE cardbi_test;\n"
                + "\n".join(
                    f"DROP VIEW IF EXISTS cardbi_test.`{name}`;\n" + definition + ";"
                    for name, definition in zip(view_names, original_views, strict=True)
                )
            )
        _test_admin_sql(
            "\n".join(f"DROP USER IF EXISTS '{name}'@'%';" for name in accounts.values())
        )


def test_converged_roles_preserve_revision09_definer_boundaries(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    with _converged_test_roles(mysql_engine):
        with mysql_engine.connect() as connection:
            routine_definers = dict(
                connection.exec_driver_sql(
                    "SELECT routine_name,definer FROM information_schema.routines "
                    "WHERE routine_schema=DATABASE()"
                ).all()
            )
            view_definers = dict(
                connection.exec_driver_sql(
                    "SELECT table_name,definer FROM information_schema.views "
                    "WHERE table_schema=DATABASE()"
                ).all()
            )
        assert {routine_definers[name] for name in REPORT_ROUTINES_09} == {
            "cardbi_s1_report_definer@%"
        }
        assert {
            definer for name, definer in routine_definers.items() if name not in REPORT_ROUTINES_09
        } == {"cardbi_s1_definer@%"}
        assert {view_definers[name] for name in PUBLISHED_VIEWS_09} == {
            "cardbi_s1_report_definer@%"
        }


def test_converged_roles_support_intent_attachments_and_operator_fact_workflow(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    with _converged_test_roles(mysql_engine) as roles:
        with mysql_engine.connect() as connection:
            assert set(
                connection.exec_driver_sql(
                    "SELECT DISTINCT DEFINER FROM information_schema.ROUTINES "
                    "WHERE ROUTINE_SCHEMA=DATABASE() AND ROUTINE_NAME LIKE '%%p0%%'"
                ).scalars()
            ) == {"cardbi_s1_definer@%"}
        definer_grants = _test_admin_sql("SHOW GRANTS FOR 'cardbi_s1_definer'@'%';")
        assert " ON `cardbi_test`.*" not in definer_grants
        grant_lines = definer_grants.splitlines()[1:]
        assert all("GRANT OPTION" not in line for line in grant_lines)
        assert all(
            " ON *.*" not in line or line.startswith("GRANT USAGE ON *.*") for line in grant_lines
        )
        for line in grant_lines:
            privileges, separator, target = line.partition(" ON ")
            assert separator == " ON "  # No inherited role grants.
            if target.startswith("PROCEDURE "):
                assert privileges == "GRANT EXECUTE"
            else:
                # Column grants are separate from effective table-wide rights.
                assert not re.search(r"\bUPDATE\b", re.sub(r"UPDATE \([^)]*\)", "", privileges))
                assert "EXECUTE" not in privileges
        table_privileges = _test_admin_sql(
            "SELECT CONCAT(TABLE_NAME,':',PRIVILEGE_TYPE) AS table_privilege "
            "FROM information_schema.TABLE_PRIVILEGES "
            "WHERE GRANTEE=\"'cardbi_s1_definer'@'%'\" AND TABLE_SCHEMA='cardbi_test' "
            "ORDER BY TABLE_NAME,PRIVILEGE_TYPE;"
        ).splitlines()[1:]
        assert set(table_privileges) == {
            "alembic_version:SELECT",
            "ingestion_attempt:SELECT",
            "ingestion_batch:SELECT",
            "input_version:SELECT",
            "input_version_member:SELECT",
            "p0_campaign:SELECT",
            "p0_campaign_unit:SELECT",
            "p0_continuation_audit:SELECT",
            "p0_continuation_audit:INSERT",
            "p0_execution_intent:SELECT",
            "p0_execution_intent:INSERT",
            "p0_managed_node_approval:SELECT",
            "p0_managed_node_approval:INSERT",
            "smartbi_extraction_attempt:SELECT",
            "smartbi_extraction_checkpoint:SELECT",
            "smartbi_extraction_unit:SELECT",
            "smartbi_package:SELECT",
            "smartbi_source_effect_resolution:SELECT",
            "smartbi_source_effect_resolution:INSERT",
        }
        assert {
            match[1]
            for line in grant_lines
            if (match := re.search(r"ON PROCEDURE `cardbi_test`\.`([^`]+)`", line))
        } == {
            "lock_p0_authorization_scope",
            "validate_p0_affected_chains",
            "validate_p0_current_authorization",
            "validate_p0_affected_chains_read_view",
            "validate_p0_current_authorization_read_view",
            "reconcile_p0_runtime_source",
            "authorize_p0_dispatch",
            "validate_p0_source_start",
            "inspect_p0_continuation_decision",
            "record_smartbi_source_effect_resolution",
            "create_p0_execution_intent",
            "evaluate_p0_execution_intent",
            "recover_p0_execution_intent",
            "reconcile_p0_registration_evidence",
            "assert_p0_downgrade_safe",
            "attach_p0_source_evidence",
            "attach_p0_input_evidence",
            "record_p0_managed_node_approval",
            "record_p0_continuation",
            "inspect_p0_readiness",
            "inspect_p0_readiness_definition",
            "inspect_p0_campaign_status",
            "inspect_p0_campaign_report",
            "rebind_p0_execution_intent",
            "inspect_p0_rebound_intent",
        }
        column_privileges = _test_admin_sql(
            "SELECT CONCAT(TABLE_NAME,'.',COLUMN_NAME,':',PRIVILEGE_TYPE) AS column_privilege "
            "FROM information_schema.COLUMN_PRIVILEGES "
            "WHERE GRANTEE=\"'cardbi_s1_definer'@'%'\" AND TABLE_SCHEMA='cardbi_test' "
            "ORDER BY TABLE_NAME,COLUMN_NAME,PRIVILEGE_TYPE;"
        ).splitlines()[1:]
        assert set(column_privileges) == {
            "smartbi_extraction_unit.updated_at_utc:UPDATE",
            *(
                f"p0_execution_intent.{column}:UPDATE"
                for column in (
                    "intent_token",
                    "approval_token",
                    "readiness_sha256",
                    "attestation_version",
                    "cli_artifact_sha256",
                    "cli_version",
                    "capability_profile_id",
                    "capability_profile_sha256",
                    "profile_contract",
                    "profile_root_identity_sha256",
                    "profile_root_acl_sha256",
                    "profile_mode",
                    "created_at_utc",
                )
            ),
            *(
                f"p0_campaign_unit.{column}:UPDATE"
                for column in (
                    "control_state",
                    "formal_launch_consumed",
                    "smartbi_unit_id",
                    "smartbi_attempt_id",
                    "smartbi_package_id",
                    "input_version_id",
                    "intent_token",
                    "cli_row_count",
                    "cli_total_rows",
                    "parsed_row_count",
                    "manifest_raw_row_count",
                    "updated_at_utc",
                )
            ),
            *(
                f"smartbi_extraction_unit.{column}:INSERT"
                for column in (
                    "source_resource_id",
                    "institution_id",
                    "business_date",
                    "status",
                    "lease_owner",
                    "lease_expires_at_utc",
                    "fencing_token",
                    "created_at_utc",
                    "updated_at_utc",
                )
            ),
        }
        collector = P0CampaignRepository(roles["collector"])
        operator = P0CampaignRepository(roles["operator"])
        _record_initial_approval(roles["operator"], manifest)
        try:
            intent = _create_intent(collector, manifest)
        except P0CampaignIntegrityError:
            # Safe permission diagnostics contain only a numeric code, operation
            # and object names; SQL/credentials and driver text stay suppressed.
            with roles["collector"].connect() as connection:
                try:
                    _call_intent(connection, manifest)
                except DBAPIError as error:
                    message = str(error.orig.args[1])
                    verb = re.match(r"([A-Z]+) command denied", message)
                    objects = re.findall(r"(?:table|routine|column) '([a-z0-9_.]+)'", message)
                    pytest.fail(
                        f"converged intent denied: {error.orig.args[0]}, "
                        f"{verb[1] if verb else 'unknown'}, {objects}"
                    )
            raise
        definer_grants = _test_admin_sql("SHOW GRANTS FOR 'cardbi_s1_definer'@'%';")
        assert (
            _test_admin_sql(
                "SELECT account_locked FROM mysql.user WHERE User='cardbi_s1_definer' AND Host='%';"
            ).splitlines()[-1]
            == "Y"
        )
        insert = next(
            line
            for line in definer_grants.splitlines()
            if "`cardbi_test`.`smartbi_extraction_unit`" in line and "INSERT (" in line
        )
        expected_columns = {
            "source_resource_id",
            "institution_id",
            "business_date",
            "status",
            "lease_owner",
            "lease_expires_at_utc",
            "fencing_token",
            "created_at_utc",
            "updated_at_utc",
        }
        assert (
            set(re.findall(r"`([^`]+)`", insert.split("INSERT (")[1].split(")")[0]))
            == expected_columns
        )
        update = next(
            line
            for line in definer_grants.splitlines()
            if "`cardbi_test`.`smartbi_extraction_unit`" in line and "UPDATE (" in line
        )
        assert set(re.findall(r"`([^`]+)`", update.split("UPDATE (")[1].split(")")[0])) == {
            "updated_at_utc"
        }
        # MySQL may render INSERT/UPDATE column grants on the same line. The
        # complete table-rights census above, not line grouping, proves no broad UPDATE.
        assert "GRANT OPTION" not in definer_grants
        assert _create_intent(collector, manifest) == intent
        with mysql_engine.begin() as connection:
            unit, attempt, raw, input_id = _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                source_run_id=intent.intent_token,
                include_input=True,
                omit_package=False,
            )
        _attach_exact_source(
            collector,
            manifest,
            intent.intent_token,
            smartbi_unit_id=unit,
            smartbi_attempt_id=attempt,
            smartbi_package_id=raw,
        )
        decision = _renewal(roles["operator"], manifest)
        assert operator.record_continuation(decision) == decision
        assert operator.record_continuation(decision) == decision
        with roles["operator"].connect() as connection:
            stored = (
                connection.exec_driver_sql(
                    "CALL inspect_p0_continuation_decision(%s,%s,%s)",
                    (manifest.campaign_id, manifest.manifest_sha256, decision.continuation_token),
                )
                .mappings()
                .one()
            )
            assert stored["continuation_token"] == decision.continuation_token
            assert "database_actor" not in stored
            for campaign, digest, token in (
                (
                    manifest.campaign_id.upper(),
                    manifest.manifest_sha256,
                    decision.continuation_token,
                ),
                (manifest.campaign_id, "f" * 64, decision.continuation_token),
                (manifest.campaign_id, manifest.manifest_sha256, "f" * 64),
            ):
                assert (
                    connection.exec_driver_sql(
                        "CALL inspect_p0_continuation_decision(%s,%s,%s)",
                        (campaign, digest, token),
                    ).all()
                    == []
                )
            assert (
                connection.exec_driver_sql("SELECT CURRENT_USER()").scalar_one()
                == "cardbi_s1_operator@%"
            )
            for statement in (
                "SELECT * FROM p0_continuation_audit",
                "SELECT * FROM p0_managed_node_approval",
                "UPDATE p0_continuation_audit SET actor=actor WHERE 1=0",
                "DELETE FROM p0_continuation_audit WHERE 1=0",
                "SELECT * FROM cardbi_dev.p0_campaign_unit",
                "SELECT * FROM mysql.user",
                "CALL lock_p0_authorization_scope('x')",
                "CALL validate_p0_affected_chains('x',REPEAT('a',64),2,@safe)",
            ):
                with pytest.raises(DBAPIError):
                    connection.exec_driver_sql(statement)
                connection.rollback()
            grants = "\n".join(connection.exec_driver_sql("SHOW GRANTS").scalars())
            assert "GRANT OPTION" not in grants and " ON `cardbi_test`.*" not in grants
        loss = _commit_loss_engine(roles["operator"], "after_commit")
        try:
            assert P0CampaignRepository(loss).record_continuation(decision) == decision
        finally:
            loss.dispose()
        assert _create_intent(collector, manifest).ordinal == 2
        assert input_id is not None
        ingestion = P0CampaignRepository(roles["ingestion"])
        assert (
            ingestion.attach_input_evidence(
                manifest.campaign_id, 1, manifest.manifest_sha256, input_id.hex()
            ).state
            is P0EvidenceState.INPUT_COMMITTED
        )
        assert (
            _attach_exact_source(
                collector,
                manifest,
                intent.intent_token,
                smartbi_unit_id=unit,
                smartbi_attempt_id=attempt,
                smartbi_package_id=raw,
            ).state
            is P0EvidenceState.INPUT_COMMITTED
        )
        for role, statements in {
            "collector": [
                "UPDATE p0_campaign_unit SET control_state=control_state WHERE 1=0",
                "UPDATE smartbi_extraction_attempt SET source_effect_resolution=NULL WHERE 1=0",
                "CALL attach_p0_input_evidence('x',1,REPEAT('a',64),REPEAT('b',64),UTC_TIMESTAMP(6))",
                "CREATE TABLE forbidden (id INT)",
                "GRANT SELECT ON cardbi_test.p0_campaign TO 'cardbi_s1_collector'@'%%'",
            ],
            "ingestion": [
                "CALL attach_p0_source_evidence('x',1,REPEAT('a',64),REPEAT('b',64),1,1,NULL,REPEAT('c',64),'1',NULL,NULL,NULL,NULL,UTC_TIMESTAMP(6))",
                "DELETE FROM p0_execution_intent WHERE 1=0",
            ],
        }.items():
            with roles[role].connect() as connection:
                for statement in statements:
                    with pytest.raises(DBAPIError):
                        connection.exec_driver_sql(statement)
                    connection.rollback()


def test_converged_operator_can_record_source_effect_resolution(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    identity = UnitIdentity("card_order2.v1", "operator-role-inst", date(2026, 10, 8))
    now = _database_now(mysql_engine).replace(tzinfo=timezone.utc) - timedelta(seconds=10)
    repository = _ExtractionLedgerRepository(
        mysql_engine,
        initial_checkpoint_date=identity.business_date - timedelta(days=1),
    )
    lease = repository.acquire_unit(identity, "operator-role-worker", timedelta(seconds=20), now)
    assert lease is not None
    attempt = repository.start_attempt(lease, "operator-role-run", now)
    generation = repository.mark_source_effect_active(lease, attempt, now + timedelta(seconds=1))
    repository.mark_source_effect_unknown(lease, attempt, now + timedelta(seconds=2))
    evidence = ProcessAbsenceEvidence(
        identity=identity,
        unit_id=lease.unit_id,
        attempt_id=attempt,
        source_effect_generation=generation,
        operator_identity="ops.user@example.internal",
        evidence_reference=("urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614" + "174321"),
        evidence_sha256="a" * 64,
        observed_at_utc=now + timedelta(seconds=3),
        reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
    )

    with _converged_test_roles(mysql_engine) as roles:
        SourceEffectResolutionOperator(roles["operator"]).record(
            evidence, now + timedelta(seconds=4)
        )

    with mysql_engine.connect() as connection:
        stored = connection.exec_driver_sql(
            "SELECT operator_identity,database_actor FROM smartbi_source_effect_resolution "
            "WHERE attempt_id=%s AND source_effect_generation=%s",
            (attempt, generation),
        ).one()
    assert stored.operator_identity == evidence.operator_identity
    actor, separator, client_host = stored.database_actor.partition("@")
    assert actor == "cardbi_s1_operator"
    assert separator == "@" and client_host


def test_converged_collector_can_start_only_the_exact_p0_bound_round2_attempt(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    with _converged_test_roles(mysql_engine) as roles:
        collector = P0CampaignRepository(roles["collector"])
        _record_initial_approval(roles["operator"], manifest)
        intent = _create_intent(collector, manifest)
        identity = manifest.units[0].batch_identity
        ledger = _ExtractionLedgerRepository(
            roles["collector"], initial_checkpoint_date=date(2026, 7, 31)
        )
        now = datetime.now(timezone.utc)
        lease = ledger.acquire_unit(
            UnitIdentity(
                identity.source_resource_id, identity.institution_id, identity.business_date
            ),
            "converged-worker",
            timedelta(minutes=5),
            now,
        )
        assert lease is not None
        with pytest.raises(PackageConflictError):
            ledger.start_attempt(
                lease,
                AttemptIdentity("foreign-attempt", "foreign-run", 1, 1, AttemptKind.SOURCE),
                now,
            )
        attempt = ledger.start_attempt(
            lease,
            AttemptIdentity("bound-attempt", intent.intent_token, 1, 1, AttemptKind.SOURCE),
            now,
        )
        assert attempt > 0
        generation = ledger.mark_source_effect_active(lease, attempt, now)
        with ledger.source_launch_guard(lease, attempt, generation, lambda: now) as record:
            record(LaunchIdentity("a" * 32, 12345))
        with mysql_engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT source_run_id FROM smartbi_extraction_attempt"
                ).scalar_one()
                == intent.intent_token
            )
            assert (
                connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM smartbi_extraction_attempt"
                ).scalar_one()
                == 1
            )


def _p0_source_lease(
    engine: Engine, manifest: P0CampaignManifest, *, ordinal: int = 1
) -> tuple[_ExtractionLedgerRepository, Lease]:
    identity = manifest.units[ordinal - 1].batch_identity
    ledger = _ExtractionLedgerRepository(engine, initial_checkpoint_date=date(2026, 7, 31))
    lease = ledger.acquire_unit(
        UnitIdentity(identity.source_resource_id, identity.institution_id, identity.business_date),
        "p0-allowance-worker",
        timedelta(minutes=5),
        datetime.now(timezone.utc),
    )
    assert lease is not None
    return ledger, lease


def _continued_intent(engine: Engine, manifest: P0CampaignManifest):
    """Use one clock for the synthetic audit and its subsequent request.

    These tests exercise authorization changes, not host/container clock skew.
    Production keeps the original chronology rejection; the test request takes
    its timestamp from the same database as the approval/continuation fixtures.
    """
    repository = P0CampaignRepository(
        engine, clock=lambda: _database_now(engine).replace(tzinfo=timezone.utc)
    )
    return _create_intent(repository, manifest)


def test_registered_p0_unit_without_intent_rejects_attempt_before_runner(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest)
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM p0_campaign_unit "
                "WHERE source_resource_id=%s AND institution_id=%s AND business_date=%s",
                (
                    lease.identity.source_resource_id,
                    lease.identity.institution_id,
                    lease.identity.business_date,
                ),
            ).scalar_one()
            == 1
        )
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 0
        )

    runner_calls: list[int] = []
    service = ExtractionLedgerService(
        lambda: ledger, max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    identity = AttemptIdentity("p0-without-intent", "not-an-intent", 1, 1, AttemptKind.SOURCE)

    with pytest.raises(PackageConflictError):
        service.run_source(lease, identity, datetime.now(timezone.utc), runner_calls.append)

    assert runner_calls == []
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt"
            ).scalar_one()
            == 0
        )


def test_converged_p0_token_rejects_second_attempt_after_failure_before_runner(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    with _converged_test_roles(mysql_engine) as roles:
        _record_initial_approval(roles["operator"], manifest)
        intent = _create_intent_without_approval(P0CampaignRepository(roles["collector"]), manifest)
        ledger, lease = _p0_source_lease(roles["collector"], manifest)
        now = datetime.now(timezone.utc)
        first_identity = AttemptIdentity("p0-first", intent.intent_token, 1, 1, AttemptKind.SOURCE)
        first = ledger.start_attempt(lease, first_identity, now)
        assert ledger.start_attempt(lease, first_identity, now) == first
        ledger.record_attempt(lease, first, AttemptOutcome.failed("SOURCE_TIMEOUT"), now)
        runner_calls: list[int] = []
        service = ExtractionLedgerService(
            lambda: ledger, max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
        )
        second = AttemptIdentity("p0-second", intent.intent_token, 1, 1, AttemptKind.SOURCE)

        with pytest.raises(PackageConflictError):
            service.run_source(lease, second, now, runner_calls.append)

        assert runner_calls == []
        with mysql_engine.connect() as connection:
            assert connection.exec_driver_sql(
                "SELECT run_id,status,source_attempt,retry_ordinal "
                "FROM smartbi_extraction_attempt WHERE unit_id=%s",
                (lease.unit_id,),
            ).all() == [("p0-first", "failed", 1, 1)]
            assert (
                connection.exec_driver_sql(
                    "SELECT status FROM smartbi_extraction_unit WHERE unit_id=%s", (lease.unit_id,)
                ).scalar_one()
                == "running"
            )
            assert (
                connection.exec_driver_sql("SELECT COUNT(*) FROM smartbi_package").scalar_one() == 0
            )


@pytest.mark.parametrize("source_attempt,retry_ordinal", [(2, 1), (1, 2)])
def test_p0_start_rejects_nonfirst_source_or_retry_ordinal(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    source_attempt: int,
    retry_ordinal: int,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest)
    identity = AttemptIdentity(
        "p0-invalid-sequence",
        intent.intent_token,
        source_attempt,
        retry_ordinal,
        AttemptKind.SOURCE,
    )

    with pytest.raises(PackageConflictError):
        ledger.start_attempt(lease, identity, datetime.now(timezone.utc))

    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt"
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
def test_p0_exact_attempt_recovers_unknown_commit_and_remains_idempotent(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    boundary: str,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest)
    identity = AttemptIdentity("p0-commit-loss", intent.intent_token, 1, 1, AttemptKind.SOURCE)
    engine = _commit_loss_engine(mysql_engine, boundary)
    recovering_ledger = _ExtractionLedgerRepository(
        engine, initial_checkpoint_date=date(2026, 7, 31)
    )
    service = ExtractionLedgerService(
        lambda: recovering_ledger, max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    try:
        first = service.start_attempt(lease, identity, datetime.now(timezone.utc))
        assert ledger.inspect_start_attempt(lease, identity) == first
        assert ledger.start_attempt(lease, identity, datetime.now(timezone.utc)) == first
        with mysql_engine.connect() as connection:
            assert connection.exec_driver_sql(
                "SELECT attempt_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind "
                "FROM smartbi_extraction_attempt WHERE unit_id=%s",
                (lease.unit_id,),
            ).all() == [(first, "p0-commit-loss", intent.intent_token, 1, 1, "source")]
    finally:
        engine.dispose()


@pytest.mark.parametrize("mutation", ["source_run", "source_attempt", "retry_ordinal", "kind"])
def test_p0_unknown_commit_inspection_requires_exact_attempt_identity(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    mutation: str,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest)
    identity = AttemptIdentity("p0-exact-inspection", intent.intent_token, 1, 1, AttemptKind.SOURCE)
    first = ledger.start_attempt(lease, identity, datetime.now(timezone.utc))
    changed = {
        "source_run": replace(identity, source_run_id="foreign-run"),
        "source_attempt": replace(identity, source_attempt=2),
        "retry_ordinal": replace(identity, retry_ordinal=2),
        "kind": replace(identity, kind=AttemptKind.CANCELLATION),
    }[mutation]

    assert ledger.inspect_start_attempt(lease, changed) is None
    with pytest.raises(PackageConflictError):
        ledger.start_attempt(lease, changed, datetime.now(timezone.utc))
    assert ledger.inspect_start_attempt(lease, identity) == first


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "READ COMMITTED"])
def test_p0_allowance_reads_current_attempt_after_source_lock_with_old_snapshot(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    isolation: str,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest)
    engine = create_engine(mysql_engine.url, poolclass=NullPool, isolation_level=isolation)
    stale_ledger = _ExtractionLedgerRepository(engine, initial_checkpoint_date=date(2026, 7, 31))
    snapshotted, release = Event(), Event()

    def old_snapshot(connection: Connection) -> None:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt"
            ).scalar_one()
            == 0
        )
        snapshotted.set()
        assert release.wait(15)

    event.listen(engine, "begin", old_snapshot)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                stale_ledger.start_attempt,
                lease,
                AttemptIdentity("p0-race-loser", intent.intent_token, 1, 1, AttemptKind.SOURCE),
                datetime.now(timezone.utc),
            )
            assert snapshotted.wait(10)
            try:
                first = ledger.start_attempt(
                    lease,
                    AttemptIdentity(
                        "p0-race-winner", intent.intent_token, 1, 1, AttemptKind.SOURCE
                    ),
                    datetime.now(timezone.utc),
                )
            finally:
                release.set()
            with pytest.raises(PackageConflictError):
                future.result(timeout=15)
        with mysql_engine.connect() as connection:
            assert connection.exec_driver_sql(
                "SELECT attempt_id,run_id FROM smartbi_extraction_attempt WHERE unit_id=%s",
                (lease.unit_id,),
            ).all() == [(first, "p0-race-winner")]
    finally:
        release.set()
        engine.dispose()


@pytest.mark.parametrize("mutation", ["unknown", "superseded", "halt_time", "foreign_chain"])
def test_cached_p0_intent_rechecks_current_authority_before_runner(
    p0_repository: P0CampaignRepository, mysql_engine: Engine, mutation: str
) -> None:
    manifest, _, _, previous_attempt, _, _ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    p0_repository.record_continuation(decision)
    intent = _continued_intent(mysql_engine, manifest)
    assert intent.ordinal == 2
    ledger, lease = _p0_source_lease(mysql_engine, manifest, ordinal=2)
    with mysql_engine.begin() as connection:
        if mutation == "unknown":
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown',"
                "source_effect_unknown_at_utc=UTC_TIMESTAMP(6) WHERE attempt_id=%s",
                (previous_attempt,),
            )
        elif mutation == "superseded":
            connection.exec_driver_sql(
                "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                + APPROVAL_BINDING_SQL
                + ",%s,%s)",
                (
                    "f" * 64,
                    manifest.campaign_id,
                    manifest.manifest_sha256,
                    "2" * 64,
                    decision.renewed_readiness_sha256,
                    "ops.user",
                    _database_now(mysql_engine),
                ),
            ).close()
        elif mutation == "halt_time":
            connection.exec_driver_sql(
                "UPDATE p0_campaign_unit SET updated_at_utc=UTC_TIMESTAMP(6) WHERE ordinal=1"
            )
        else:
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET source_run_id=%s WHERE attempt_id=%s",
                ("1" * 64, previous_attempt),
            )
    calls: list[int] = []
    service = ExtractionLedgerService(
        lambda: ledger, max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    with pytest.raises(PackageConflictError):
        service.run_source(
            lease,
            AttemptIdentity("cached-start", intent.intent_token, 1, 1, AttemptKind.SOURCE),
            datetime.now(timezone.utc),
            calls.append,
        )
    assert calls == []
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE unit_id=%s", (lease.unit_id,)
            ).scalar_one()
            == 0
        )


def test_authoritative_campaign_failure_cannot_be_reclassified_by_operator(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest, _, _, attempt, _, _ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    # These are emitted codes for the plan's explicit campaign-wide causes.
    codes = (
        "SMARTBI_AUTHENTICATION_FAILED",
        "SMARTBI_PERMISSION_DENIED",
        "SMARTBI_TOOL_EXPIRED",
        "SMARTBI_CREDENTIAL_EXPIRED",
        "SMARTBI_ARTIFACT_INVALID",
        "SMARTBI_TOOL_NOT_FOUND",
        "SMARTBI_TOOL_UNSUPPORTED",
        "SMARTBI_TOOL_HEALTH_INVALID",
        "SMARTBI_CREDENTIAL_HEALTH_INVALID",
        "SMARTBI_HEALTH_EVIDENCE_MISMATCH",
        "SMARTBI_BATCH_MISMATCH",
        "INSTITUTION_MISMATCH",
        "BUSINESS_DATE_MISMATCH",
        "SMARTBI_SCHEMA_ERROR",
        "SCHEMA_MISMATCH",
        "SCHEMA_DRIFT",
        "PROHIBITED_CARD_DATA",
        "SMARTBI_CREDENTIAL_SETUP_FAILED",
        "SMARTBI_UNTRUSTED_HOME",
        "SMARTBI_INTERNAL_FAILURE",
        "UNRECOGNIZED_SECURITY_FAILURE",
    )
    for code in codes:
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE smartbi_extraction_attempt SET status='failed',safe_error_code=%s "
                "WHERE attempt_id=%s",
                (code, attempt),
            )
        for cause in (
            "source_change",
            "candidate_key_failure",
            "same_key_content_change",
            "incomplete_extraction",
        ):
            with pytest.raises(P0CampaignIntegrityError):
                p0_repository.record_continuation(replace(decision, classified_cause=cause))
        assert _call_new_intent_outcome(mysql_engine, manifest, ordinal=2) == "stopped"
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_continuation_audit").scalar_one()
            == 0
        )


def test_authoritative_campaign_failure_blocks_new_intent(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest, _, _, attempt, _, _ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    p0_repository.record_continuation(decision)
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET status='failed',"
            "safe_error_code='SMARTBI_AUTHENTICATION_FAILED' WHERE attempt_id=%s",
            (attempt,),
        )
    assert _call_new_intent_outcome(mysql_engine, manifest, ordinal=2) == "stopped"


def test_missing_failure_code_is_fail_closed(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest, _, _, attempt, _, _ = _halt(p0_repository, mysql_engine)
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET status='failed',safe_error_code=NULL "
            "WHERE attempt_id=%s",
            (attempt,),
        )
    decision = _renewal(mysql_engine, manifest)
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.record_continuation(decision)
    assert _call_new_intent_outcome(mysql_engine, manifest, ordinal=2) == "stopped"


@pytest.mark.parametrize(
    "code",
    [
        "SMARTBI_TIMEOUT",
        "SMARTBI_CONNECTION_RESET",
        "SMARTBI_SOURCE_UNAVAILABLE",
        "SMARTBI_ROW_COUNT_MISMATCH",
    ],
)
def test_actual_unit_local_source_failure_still_allows_a_later_attempt(
    p0_repository: P0CampaignRepository, mysql_engine: Engine, code: str
) -> None:
    manifest, _, _, previous_attempt, _, _ = _halt(p0_repository, mysql_engine)
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET status='failed',safe_error_code=%s "
            "WHERE attempt_id=%s",
            (code, previous_attempt),
        )
    decision = _renewal(mysql_engine, manifest)
    p0_repository.record_continuation(decision)
    intent = _continued_intent(mysql_engine, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest, ordinal=2)
    assert (
        ledger.start_attempt(
            lease,
            AttemptIdentity("allowed-later", intent.intent_token, 1, 1, AttemptKind.SOURCE),
            datetime.now(timezone.utc),
        )
        > 0
    )


@pytest.mark.parametrize("mutation", ["unknown", "superseded"])
def test_cached_authority_uses_current_reads_after_old_rr_snapshot(
    p0_repository: P0CampaignRepository, mysql_engine: Engine, mutation: str
) -> None:
    manifest, _, _, previous_attempt, _, _ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    p0_repository.record_continuation(decision)
    intent = _continued_intent(mysql_engine, manifest)
    _, lease = _p0_source_lease(mysql_engine, manifest, ordinal=2)
    stale_engine = create_engine(
        mysql_engine.url, poolclass=NullPool, isolation_level="REPEATABLE READ"
    )
    ledger = _ExtractionLedgerRepository(stale_engine, initial_checkpoint_date=date(2026, 7, 31))
    snapshotted, release = Event(), Event()
    calls: list[int] = []

    def old_snapshot(connection: Connection) -> None:
        connection.exec_driver_sql("SELECT COUNT(*) FROM p0_managed_node_approval")
        snapshotted.set()
        assert release.wait(15)

    event.listen(stale_engine, "begin", old_snapshot)
    service = ExtractionLedgerService(
        lambda: ledger, max_attempts=1, backoff_seconds=0, sleeper=lambda _: None
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                service.run_source,
                lease,
                AttemptIdentity("stale-authority", intent.intent_token, 1, 1, AttemptKind.SOURCE),
                datetime.now(timezone.utc),
                calls.append,
            )
            assert snapshotted.wait(10)
            try:
                with mysql_engine.begin() as connection:
                    if mutation == "unknown":
                        connection.exec_driver_sql(
                            "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown',"
                            "source_effect_unknown_at_utc=UTC_TIMESTAMP(6) WHERE attempt_id=%s",
                            (previous_attempt,),
                        )
                    else:
                        connection.exec_driver_sql(
                            "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                            + APPROVAL_BINDING_SQL
                            + ",%s,%s)",
                            (
                                "f" * 64,
                                manifest.campaign_id,
                                manifest.manifest_sha256,
                                "2" * 64,
                                decision.renewed_readiness_sha256,
                                "ops.user",
                                _database_now(mysql_engine),
                            ),
                        ).close()
            finally:
                release.set()
            with pytest.raises(PackageConflictError):
                future.result(timeout=15)
        assert calls == []
    finally:
        release.set()
        stale_engine.dispose()


def _call_new_intent_outcome(engine: Engine, manifest: P0CampaignManifest, *, ordinal: int) -> str:
    with engine.begin() as connection:
        return _call_intent(connection, manifest, ordinal=ordinal)


def test_first_p0_cancellation_is_rejected_before_runner(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest)
    calls: list[int] = []
    service = ExtractionLedgerService(
        lambda: ledger, max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    with pytest.raises(PackageConflictError):
        service.run_source(
            lease,
            AttemptIdentity("first-cancel", intent.intent_token, 1, 1, AttemptKind.CANCELLATION),
            datetime.now(timezone.utc),
            calls.append,
        )
    assert calls == []
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt"
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "READ COMMITTED"])
def test_same_p0_attempt_is_visible_after_insert_ignore_in_old_snapshot(
    p0_repository: P0CampaignRepository, mysql_engine: Engine, isolation: str
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest)
    identity = AttemptIdentity(
        "same-id-old-snapshot", intent.intent_token, 1, 1, AttemptKind.SOURCE
    )
    stale_engine = create_engine(mysql_engine.url, poolclass=NullPool, isolation_level=isolation)
    stale_ledger = _ExtractionLedgerRepository(
        stale_engine, initial_checkpoint_date=date(2026, 7, 31)
    )
    snapshotted, release = Event(), Event()

    def old_snapshot(connection: Connection) -> None:
        assert connection.exec_driver_sql(
            "SELECT @@transaction_isolation"
        ).scalar_one() == isolation.replace(" ", "-")
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt"
            ).scalar_one()
            == 0
        )
        snapshotted.set()
        assert release.wait(15)

    event.listen(stale_engine, "begin", old_snapshot)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                stale_ledger.start_attempt, lease, identity, datetime.now(timezone.utc)
            )
            assert snapshotted.wait(10)
            try:
                first = ledger.start_attempt(lease, identity, datetime.now(timezone.utc))
            finally:
                release.set()
            assert future.result(timeout=15) == first
        with mysql_engine.connect() as connection:
            assert connection.exec_driver_sql(
                "SELECT attempt_id,run_id FROM smartbi_extraction_attempt WHERE unit_id=%s",
                (lease.unit_id,),
            ).all() == [(first, identity.durable_id)]
    finally:
        release.set()
        stale_engine.dispose()


def test_unknown_commit_recovery_rechecks_current_authority_before_runner(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest, _, _, _, _, _ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    p0_repository.record_continuation(decision)
    intent = _continued_intent(mysql_engine, manifest)
    _, lease = _p0_source_lease(mysql_engine, manifest, ordinal=2)
    identity = AttemptIdentity(
        "lost-ack-revalidation", intent.intent_token, 1, 1, AttemptKind.SOURCE
    )

    def supersede_authority() -> None:
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql(
                "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                + APPROVAL_BINDING_SQL
                + ",%s,%s)",
                (
                    "f" * 64,
                    manifest.campaign_id,
                    manifest.manifest_sha256,
                    "2" * 64,
                    decision.renewed_readiness_sha256,
                    "ops.user",
                    _database_now(mysql_engine),
                ),
            ).close()

    fault_engine = _commit_loss_engine(mysql_engine, "after_commit", supersede_authority)
    fault_ledger = _ExtractionLedgerRepository(
        fault_engine, initial_checkpoint_date=date(2026, 7, 31)
    )
    service = ExtractionLedgerService(
        lambda: fault_ledger, max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    runner_calls: list[int] = []
    try:
        with pytest.raises(PackageConflictError):
            service.run_source(
                lease,
                identity,
                datetime.now(timezone.utc),
                runner_calls.append,
            )
        assert runner_calls == []
        with mysql_engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE unit_id=%s",
                    (lease.unit_id,),
                ).scalar_one()
                == 1
            )
    finally:
        fault_engine.dispose()


@pytest.mark.parametrize("start_boundary", ["start", "recovery"])
@pytest.mark.parametrize("mutation", ["approval", "continuation"])
def test_launch_boundary_rechecks_authority_after_start_or_recovery(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    tmp_path: Path,
    start_boundary: str,
    mutation: str,
) -> None:
    manifest, *_ = _halt(p0_repository, mysql_engine)
    decision = _renewal(mysql_engine, manifest)
    p0_repository.record_continuation(decision)
    intent = _continued_intent(mysql_engine, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest, ordinal=2)
    identity = AttemptIdentity("launch-boundary", intent.intent_token, 1, 1, AttemptKind.SOURCE)
    start_engine = (
        _commit_loss_engine(mysql_engine, "after_commit")
        if start_boundary == "recovery"
        else mysql_engine
    )
    start_ledger = _ExtractionLedgerRepository(
        start_engine, initial_checkpoint_date=date(2026, 7, 31)
    )
    service = ExtractionLedgerService(
        lambda: start_ledger, max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    launched: list[tuple] = []
    changed: list[str] = []

    def mutate(stage: str) -> None:
        if stage != "launcher_boundary":
            return
        if mutation == "approval":
            with mysql_engine.begin() as connection:
                connection.exec_driver_sql(
                    "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                    + APPROVAL_BINDING_SQL
                    + ",%s,%s)",
                    (
                        "f" * 64,
                        manifest.campaign_id,
                        manifest.manifest_sha256,
                        "2" * 64,
                        decision.renewed_readiness_sha256,
                        "ops.user",
                        _database_now(mysql_engine),
                    ),
                ).close()
        else:
            # Adversarial synthetic audit drift must not escape a final current read.
            with mysql_engine.begin() as connection:
                connection.exec_driver_sql(
                    "UPDATE p0_continuation_audit SET renewed_readiness_sha256=%s "
                    "WHERE continuation_token=UNHEX(%s)",
                    (b"x" * 32, decision.continuation_token),
                )
        changed.append(mutation)

    def child_create(*args, **kwargs):
        launched.append(args)
        raise OSError("synthetic child boundary reached")

    def run(attempt: int) -> None:
        generation = ledger.mark_source_effect_active(lease, attempt, datetime.now(timezone.utc))
        with nullcontext(tmp_path) as home:
            runner = SmartBiProcessRunner(
                cli_home=home, temp_root=tmp_path, launcher=child_create, race_hook=mutate
            )
            command = SmartBiCommand(
                ("synthetic-cli", "--output", str(tmp_path / "source.csv")),
                SmartBiCommandIdentity(
                    "card_order2.v1", "synthetic-inst", "2026-08-01", "2026-08-01"
                ),
            )
            runner.run(
                command,
                1,
                launch_guard=lambda: ledger.source_launch_guard(
                    lease, attempt, generation, lambda: datetime.now(timezone.utc)
                ),
            )

    try:
        with pytest.raises(PackageConflictError):
            service.run_source(lease, identity, datetime.now(timezone.utc), run)
        assert changed == [mutation]
        assert launched == []
        with mysql_engine.connect() as connection:
            assert connection.exec_driver_sql(
                "SELECT COUNT(*),COUNT(source_launch_id) FROM smartbi_extraction_attempt "
                "WHERE unit_id=%s",
                (lease.unit_id,),
            ).one() == (1, 0)
    finally:
        if start_engine is not mysql_engine:
            start_engine.dispose()


def test_p0_source_start_locks_full_scope_before_target_lease(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    ledger, lease = _p0_source_lease(mysql_engine, manifest)
    statements: list[str] = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        normalized = " ".join(statement.split())
        if (
            normalized.startswith("CALL validate_p0_source_start")
            or (
                normalized.startswith(
                    "SELECT status,lease_owner,lease_expires_at_utc,fencing_token"
                )
                and "FROM smartbi_extraction_unit" in normalized
            )
            or (
                normalized.startswith("SELECT status,fencing_token,source_effect_state")
                and "FOR UPDATE" in normalized
            )
        ):
            statements.append(normalized)

    event.listen(mysql_engine, "before_cursor_execute", capture)
    try:
        attempt = ledger.start_attempt(
            lease,
            AttemptIdentity("ordered-source-locks", intent.intent_token, 1, 1, AttemptKind.SOURCE),
            datetime.now(timezone.utc),
        )
    finally:
        event.remove(mysql_engine, "before_cursor_execute", capture)

    assert len(statements) >= 2
    assert statements[0].startswith("CALL validate_p0_source_start")
    assert statements[1].startswith("SELECT status,lease_owner,lease_expires_at_utc,fencing_token")

    generation = ledger.mark_source_effect_active(lease, attempt, datetime.now(timezone.utc))
    statements.clear()
    event.listen(mysql_engine, "before_cursor_execute", capture)
    try:
        with ledger.source_launch_guard(
            lease, attempt, generation, lambda: datetime.now(timezone.utc)
        ) as record:
            record(LaunchIdentity("a" * 32, 12345))
    finally:
        event.remove(mysql_engine, "before_cursor_execute", capture)
    assert statements[0].startswith("CALL validate_p0_source_start")
    assert statements[1].startswith("SELECT status,lease_owner,lease_expires_at_utc,fencing_token")
    assert statements[2].startswith("SELECT status,fencing_token,source_effect_state")


def test_intent_requires_current_approval_before_any_unit(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    with mysql_engine.begin() as connection:
        assert _call_intent(connection, manifest) == "stopped"
    with pytest.raises(P0CampaignStoppedError):
        _create_intent_without_approval(p0_repository, manifest)
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 0
        )


def test_intent_binds_latest_approval_and_readiness_on_all_repository_reads(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    _approve_initial(mysql_engine, manifest)
    decision = _renewal(mysql_engine, manifest)
    intent = _create_intent_without_approval(p0_repository, manifest)
    assert intent.approval_token == decision.approval_token
    assert intent.readiness_sha256 == decision.renewed_readiness_sha256
    assert p0_repository.inspect_intent(intent.intent_token) == intent
    assert _create_intent_without_approval(p0_repository, manifest) == intent
    with mysql_engine.connect() as connection:
        assert p0_repository._intent_for_campaign(connection, manifest.campaign_id, 1) == intent


def test_direct_intent_routine_rejects_existing_intent_after_approval_replacement(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    _approve_initial(mysql_engine, manifest)
    with mysql_engine.begin() as connection:
        assert _call_intent(connection, manifest) == "ready"
    _renewal(mysql_engine, manifest)
    with mysql_engine.begin() as connection:
        assert _call_intent(connection, manifest, token="5" * 64) == "stopped"
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM p0_execution_intent WHERE campaign_id=%s",
                (manifest.campaign_id,),
            ).scalar_one()
            == 1
        )


@pytest.mark.parametrize("prior_complete", [False, True], ids=["first-unit", "all-prior-complete"])
@pytest.mark.parametrize("boundary", ["start", "unknown-recovery", "launch"])
def test_replaced_approval_blocks_every_unit_at_each_source_boundary(
    p0_repository: P0CampaignRepository, mysql_engine: Engine, prior_complete: bool, boundary: str
) -> None:
    manifest = build_round3_manifest()
    if prior_complete:
        manifest, _, _, _, _, input_id = _halt(p0_repository, mysql_engine, package=True)
        p0_repository.attach_input_evidence(
            manifest.campaign_id, 1, manifest.manifest_sha256, input_version_id=input_id.hex()
        )
        ordinal = 2
    else:
        p0_repository.register(manifest)
        _approve_initial(mysql_engine, manifest)
        ordinal = 1
    intent = _create_intent_without_approval(p0_repository, manifest)
    assert intent.ordinal == ordinal
    ledger, lease = _p0_source_lease(mysql_engine, manifest, ordinal=ordinal)
    identity = AttemptIdentity(
        "approval-replacement", intent.intent_token, 1, 1, AttemptKind.SOURCE
    )
    calls: list[int] = []

    def replace_approval() -> None:
        _renewal(mysql_engine, manifest)

    if boundary == "launch":
        attempt = ledger.start_attempt(lease, identity, datetime.now(timezone.utc))
        generation = ledger.mark_source_effect_active(lease, attempt, datetime.now(timezone.utc))
        replace_approval()
        with pytest.raises(PackageConflictError):
            with ledger.source_launch_guard(
                lease, attempt, generation, lambda: datetime.now(timezone.utc)
            ):
                calls.append(attempt)  # Actual child-create boundary remains unreachable.
    else:
        fault_engine = (
            _commit_loss_engine(mysql_engine, "after_commit", replace_approval)
            if boundary == "unknown-recovery"
            else mysql_engine
        )
        if boundary == "start":
            replace_approval()
        service = ExtractionLedgerService(
            lambda: _ExtractionLedgerRepository(
                fault_engine, initial_checkpoint_date=date(2026, 7, 31)
            ),
            max_attempts=2,
            backoff_seconds=0,
            sleeper=lambda _: None,
        )
        try:
            with pytest.raises(PackageConflictError):
                service.run_source(lease, identity, datetime.now(timezone.utc), calls.append)
        finally:
            if fault_engine is not mysql_engine:
                fault_engine.dispose()
    assert calls == []
    # Reissuing or recovering the same immutable intent must not rebind approval.
    with pytest.raises(P0CampaignStoppedError):
        _create_intent_without_approval(p0_repository, manifest)


def test_concurrent_p0_source_starts_do_not_upgrade_shared_scope_locks(
    p0_repository: P0CampaignRepository, mysql_engine: Engine
) -> None:
    scope = _installed_test_procedure("lock_p0_authorization_scope")
    assert scope.count("business_date=v_date FOR UPDATE") == 2
    assert "business_date=v_date FOR SHARE" not in scope
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    first_ledger, first_lease = _p0_source_lease(mysql_engine, manifest, ordinal=1)
    second_ledger, second_lease = _p0_source_lease(mysql_engine, manifest, ordinal=2)
    calls_ready = Barrier(2)

    def align_calls(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("CALL validate_p0_source_start"):
            calls_ready.wait(15)

    def start_first() -> int:
        return first_ledger.start_attempt(
            first_lease,
            AttemptIdentity("concurrent-first", intent.intent_token, 1, 1, AttemptKind.SOURCE),
            datetime.now(timezone.utc),
        )

    def start_second() -> str:
        try:
            second_ledger.start_attempt(
                second_lease,
                AttemptIdentity("concurrent-second", "not-authorized", 1, 1, AttemptKind.SOURCE),
                datetime.now(timezone.utc),
            )
        except PackageConflictError:
            return "conflict"
        return "unexpected"

    event.listen(mysql_engine, "before_cursor_execute", align_calls)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(start_first)
            second = pool.submit(start_second)
            assert first.result(timeout=30) > 0
            assert second.result(timeout=30) == "conflict"
    finally:
        event.remove(mysql_engine, "before_cursor_execute", align_calls)
