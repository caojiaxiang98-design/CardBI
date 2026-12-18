"""Controller-only MySQL cases. Authoring/collection is not SQL acceptance.

Source is an explicitly synthetic file-backed authority, not SmartBI or Task4
acceptance. Uses only local_schema's exact isolated endpoint when parent runs it.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, timedelta
import hashlib
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Engine, event, func, select
from sqlalchemy.exc import OperationalError

from cardbi.connector.smartbi.encoding import canonicalize_smartbi_csv
from cardbi.contracts import BatchIdentity
from cardbi.contracts.card_order2 import CARD_ORDER2_COLUMNS
from cardbi.contracts.report_input import DateWindow, _canonical, _wire
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalDimensionScope,
    LocalLaunchKey,
    LocalReportSpec,
    LocalRunContext,
)
from cardbi.local_validation.ingestion import validate_held_local_source
from cardbi.local_validation.input_repository import MySqlLocalInputRepository
from cardbi.local_validation.repository import (
    LocalRepositoryError,
    _cleanup_values,
    _reuse_values,
    _source_id,
)
from cardbi.local_validation.schema import (
    local_input_member,
    local_input_version,
    local_job,
    local_job_unit,
    local_launch_event,
    local_ods_row_version,
    local_plan,
    local_report_snapshot,
    local_snapshot_input,
    local_source_attempt,
    local_source_unit,
)
from cardbi.local_validation.validation_contracts import LocalValidationCandidate
from cardbi.warehouse.inputs import validate_fixed_inputs
from tests.helpers.local_validation import AUB, SWIFTPASS, NOW, filters, principal
from tests.unit.local_validation.test_input_repository import fixture
from tests.unit.local_validation.test_ingestion import csv_bytes, row

pytestmark = pytest.mark.integration


class _FileAuthority:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.sources = {}
        self.active = 0

    @contextmanager
    def hold(self, attempt: LocalAttempt) -> Iterator[LocalValidationCandidate]:
        expected, evidence, path = self.sources[attempt.attempt_id]
        if (attempt.attempt_id, attempt.reuse_key) != (expected.attempt_id, expected.reuse_key):
            raise RuntimeError("synthetic-authority-mismatch")
        self.active += 1
        try:
            with canonicalize_smartbi_csv(
                path,
                CARD_ORDER2_COLUMNS,
                evidence.authoritative_count,
                private_candidate_root=self.root / uuid4().hex,
            ) as canonical:
                result = validate_held_local_source(
                    evidence, canonical, private_work_root=self.root
                )
                yield result
                # The canonical held object is still open at consumer exit.
                canonical.validate_source_unit(
                    BatchIdentity(
                        attempt.reuse_key.launch_key.source,
                        attempt.reuse_key.launch_key.institution_id,
                        attempt.reuse_key.launch_key.business_date,
                    )
                )
        finally:
            self.active -= 1


@dataclass(frozen=True)
class _InputDependencies:
    template: LocalValidationCandidate
    context: LocalRunContext
    authority: _FileAuthority

    def repository(self, engine: Engine) -> MySqlLocalInputRepository:
        return MySqlLocalInputRepository(
            engine,
            source_authority=self.authority,
            current_reuse_key=lambda key: replace(self.template.evidence.reuse_key, launch_key=key),
            worker_context=lambda: self.context,
            clock=lambda: NOW,
            sleeper=lambda _: None,
        )


@pytest.fixture
def inputs_dependencies(tmp_path):
    template, _, _, _, context = fixture()
    return _InputDependencies(template, context, _FileAuthority(tmp_path))


@pytest.fixture
def inputs_case(local_schema, tmp_path, inputs_dependencies):
    context = inputs_dependencies.context
    authority = inputs_dependencies.authority
    repository = inputs_dependencies.repository(local_schema)

    def register(
        *,
        empty=False,
        institution=AUB,
        day=date(2026, 10, 17),
        mid="0003",
        trace="synthetic-trace-001",
        amount="12.34",
        duplicates=0,
        distinct=1,
    ):
        original, attempt, job, events, _ = fixture(empty=empty)
        identity, job_id, plan_id = uuid4().hex, uuid4().hex, uuid4().hex
        key = LocalLaunchKey(attempt.reuse_key.launch_key.mode, "card_order2.v1", institution, day)
        reuse = replace(attempt.reuse_key, launch_key=key)
        events = tuple(
            replace(
                e,
                attempt_id=identity,
                event_id=uuid4().hex,
                cleanup=replace(e.cleanup, attempt_id=identity) if e.cleanup else None,
            )
            for e in events
        )
        proof = events[-1].cleanup
        events = (
            replace(events[0], evidence_sha256=hashlib.sha256(identity.encode()).hexdigest()),
            events[1],
            events[2],
            replace(
                events[-1], evidence_sha256=hashlib.sha256(_canonical(_wire(proof))).hexdigest()
            ),
        )
        source_rows = (
            []
            if empty
            else [
                row(
                    **{
                        "交易时间": f"{day.year}/{day.month}/{day.day} 0:30",
                        "机构编号": institution,
                        "商户号": mid,
                        "系统流水号": trace if distinct == 1 else f"{trace}-{index}",
                        "交易金额": amount,
                    }
                )
                for index in range(distinct)
            ]
            * (1 + duplicates)
        )
        payload = csv_bytes(source_rows)
        source = tmp_path / f"{identity}.csv"
        source.write_bytes(payload)
        evidence = replace(
            original.evidence,
            attempt_id=identity,
            reuse_key=reuse,
            cleanup=proof,
            raw_sha256=hashlib.sha256(payload).hexdigest(),
            raw_size_bytes=len(payload),
            authoritative_count=len(source_rows),
            launch_event_sha256=hashlib.sha256(_canonical(_wire(events[1]))).hexdigest(),
        )
        attempt = replace(
            attempt, attempt_id=identity, job_id=job_id, reuse_key=reuse, cleanup=proof
        )
        with local_schema.begin() as connection:
            connection.execute(
                local_plan.insert().values(
                    plan_id=plan_id,
                    actor_ref=job["actor_ref"],
                    request_sha256="a" * 64,
                    plan_sha256="b" * 64,
                    coverage_generation="synthetic",
                    coverage_state_sha256="c" * 64,
                    binding_generation=reuse.binding_generation,
                    artifact_sha256=reuse.artifact_sha256,
                    capability_sha256=reuse.capability_sha256,
                    policy_version=context.policy.version,
                    timeout_seconds=1800,
                    window_start=day,
                    window_end=day,
                    created_at_utc=attempt.confirmed_at_utc,
                    expires_at_utc=NOW + timedelta(minutes=10),
                    confirmed_at_utc=attempt.confirmed_at_utc,
                )
            )
            connection.execute(
                local_job.insert().values(
                    **{**job, "job_id": job_id},
                    plan_id=plan_id,
                    idempotency_key_sha256=identity.ljust(64, "0"),
                    created_at_utc=attempt.confirmed_at_utc,
                )
            )
            sid = _source_id(key)
            previous = connection.execute(
                select(local_source_unit.c.source_unit_id).where(
                    local_source_unit.c.source_unit_id == sid
                )
            ).scalar_one_or_none()
            if previous is None:
                connection.execute(
                    local_source_unit.insert().values(
                        source_unit_id=sid,
                        mode=key.mode.value,
                        source=key.source,
                        institution_id=institution,
                        business_date=day,
                        generation=0,
                    )
                )
            else:
                ordinal = connection.execute(
                    select(func.max(local_source_attempt.c.ordinal)).where(
                        local_source_attempt.c.source_unit_id == sid
                    )
                ).scalar_one()
                attempt = replace(attempt, ordinal=ordinal + 1)
            connection.execute(
                local_source_attempt.insert().values(
                    attempt_id=identity,
                    source_unit_id=sid,
                    job_id=job_id,
                    ordinal=attempt.ordinal,
                    active_slot=1,
                    **_reuse_values(reuse),
                    state="launched",
                    timeout_seconds=1800,
                    confirmed_by=attempt.confirmed_by,
                    confirmed_at_utc=attempt.confirmed_at_utc,
                    reserved_at_utc=attempt.reserved_at_utc,
                    **_cleanup_values(proof),
                    process_identity_sha256="d" * 64,
                )
            )
            connection.execute(
                local_source_unit.update()
                .where(local_source_unit.c.source_unit_id == sid)
                .values(active_attempt_id=identity, generation=local_source_unit.c.generation + 1)
            )
            connection.execute(
                local_job_unit.insert().values(
                    unit_id=uuid4().hex,
                    plan_id=plan_id,
                    job_id=job_id,
                    sequence=0,
                    **_reuse_values(reuse),
                    attempt_id=identity,
                )
            )
            for e in events:
                connection.execute(
                    local_launch_event.insert().values(
                        event_id=e.event_id,
                        attempt_id=identity,
                        kind=e.kind.value,
                        occurred_at_utc=e.occurred_at_utc,
                        evidence_sha256=e.evidence_sha256,
                        process_identity_sha256=e.process_identity_sha256,
                        **_cleanup_values(e.cleanup),
                    )
                )
        authority.sources[identity] = attempt, evidence, source
        with authority.hold(attempt) as candidate:
            return candidate

    return local_schema, repository, authority, register


def test_inputs_worker_role_commits_reads_and_replays(inputs_case, inputs_dependencies):
    """Catch missing worker input DML grants without borrowing the setup identity.

    DDL/GRANT and formal-canary denials remain the existing test_permissions cases;
    run those alongside this positive case rather than duplicating their probes.
    This synthetic authority does not establish runtime source-adapter acceptance.
    """
    from tests.integration.local_validation.test_permissions import _role_engine

    _, _, authority, register = inputs_case
    candidate = register(duplicates=1, distinct=2)
    with _role_engine("WORKER") as engine:
        worker = inputs_dependencies.repository(engine)
        receipt = worker.commit(candidate)
        assert (receipt.raw_count, receipt.accepted_count, receipt.duplicate_count) == (4, 2, 2)
        bundle = worker.read_fixed((receipt,))
        validate_fixed_inputs(bundle)
        assert len(bundle.rows) == 2
        assert {item.record.merchant_id for item in bundle.rows} == {"0003"}
        assert all(item.committed_at_utc == receipt.committed_at_utc for item in bundle.rows)
        assert worker.commit(candidate) == receipt
        assert worker.read_fixed((receipt,)) == bundle
    assert authority.active == 0


def test_inputs_commit_replay_duplicates_and_shared_fixed_bundle(inputs_case):
    engine, repository, authority, register = inputs_case
    candidate = register(duplicates=2)
    receipt = repository.commit(candidate)
    assert repository.commit(candidate) == receipt
    assert (receipt.raw_count, receipt.accepted_count, receipt.duplicate_count) == (3, 1, 2)
    bundle = repository.read_fixed((receipt,))
    validate_fixed_inputs(bundle)
    assert bundle.rows[0].record.merchant_id == "0003"
    assert bundle.rows[0].observed_at_utc == candidate.evidence.finished_at_utc
    assert bundle.rows[0].committed_at_utc == receipt.committed_at_utc
    assert authority.active == 0
    with engine.connect() as connection:
        assert (
            connection.execute(select(func.count()).select_from(local_input_version)).scalar_one()
            == 1
        )
        assert (
            connection.execute(select(func.count()).select_from(local_input_member)).scalar_one()
            == 1
        )


def test_inputs_complete_zero_is_real_and_not_missing(inputs_case):
    _, repository, authority, register = inputs_case
    candidate = register(empty=True)
    receipt = repository.commit(candidate)
    assert receipt.raw_count == receipt.accepted_count == receipt.duplicate_count == 0
    assert repository.read_fixed((receipt,)).rows == ()
    authority.sources[receipt.attempt_id][2].unlink()
    with pytest.raises(LocalRepositoryError):
        repository.read_fixed((receipt,))


def test_inputs_multiple_distinct_members_use_exact_sequence_and_shared_hashes(inputs_case):
    _, repository, _, register = inputs_case
    receipt = repository.commit(register(distinct=3))
    bundle = repository.read_fixed((receipt,))
    validate_fixed_inputs(bundle)
    assert receipt.raw_count == receipt.accepted_count == len(bundle.rows) == 3
    assert len({r.record.row_version_id for r in bundle.rows}) == 3


@pytest.mark.parametrize("fault", ["rollback", "deadlock", "lock-timeout"])
def test_inputs_partial_dml_whole_rollback_and_bounded_retry(inputs_case, fault):
    engine, repository, _, register = inputs_case
    candidate = register()
    fired = []

    def inject(connection, cursor, statement, parameters, execution_context, many):
        if not fired and statement.lstrip().upper().startswith("INSERT INTO LOCAL_INPUT_MEMBER"):
            fired.append(True)
            if fault == "rollback":
                raise RuntimeError("synthetic-mid-transaction")
            raise OperationalError(
                statement,
                parameters,
                Exception(1213 if fault == "deadlock" else 1205, "synthetic-retry-fault"),
            )

    event.listen(engine, "before_cursor_execute", inject)
    try:
        if fault == "rollback":
            with pytest.raises(LocalRepositoryError):
                repository.commit(candidate)
        else:
            receipt = repository.commit(candidate)
            assert repository.read_fixed((receipt,)).evidence[0].accepted_count == 1
    finally:
        event.remove(engine, "before_cursor_execute", inject)
    assert fired
    with engine.connect() as connection:
        assert connection.execute(
            select(func.count()).select_from(local_ods_row_version)
        ).scalar_one() == (0 if fault == "rollback" else 1)
        assert connection.execute(
            select(func.count()).select_from(local_input_version)
        ).scalar_one() == (0 if fault == "rollback" else 1)


def test_inputs_commit_ack_loss_reads_exact_receipt_without_write_replay(inputs_case, monkeypatch):
    engine, repository, _, register = inputs_case
    candidate = register()
    original = engine.dialect.do_commit
    fired = []

    def lost_ack(dbapi_connection):
        original(dbapi_connection)
        if not fired:
            fired.append(True)
            import pymysql

            raise pymysql.err.OperationalError(2013, "synthetic-commit-ack-loss")

    monkeypatch.setattr(engine.dialect, "do_commit", lost_ack)
    receipt = repository.commit(candidate)
    assert fired
    assert repository.read_fixed((receipt,)).evidence[0].accepted_count == 1
    assert repository.commit(candidate) == receipt


@pytest.mark.parametrize(
    "field, value",
    [
        ("owner_token", "stale"),
        ("fencing_token", 8),
        ("cancel_requested", True),
        ("lease_expires_at_utc", NOW),
    ],
)
def test_inputs_owner_fence_cancel_and_lease_gate(inputs_case, field, value):
    engine, repository, _, register = inputs_case
    candidate = register()
    with engine.begin() as connection:
        connection.execute(local_job.update().values(**{field: value}))
    with pytest.raises(LocalRepositoryError):
        repository.commit(candidate)
    with engine.connect() as connection:
        assert (
            connection.execute(select(func.count()).select_from(local_input_version)).scalar_one()
            == 0
        )


@pytest.mark.parametrize(
    "bad", ["reserved", "contained", "resumed", "cleanup", "process", "plan-date", "source-grid"]
)
def test_inputs_durable_lifecycle_and_scope_cannot_be_substituted(inputs_case, bad):
    engine, repository, _, register = inputs_case
    candidate = register()
    with engine.begin() as connection:
        if bad in ("reserved", "contained", "resumed", "cleanup"):
            connection.execute(local_launch_event.delete().where(local_launch_event.c.kind == bad))
        elif bad == "process":
            connection.execute(
                local_source_attempt.update().values(process_identity_sha256="f" * 64)
            )
        elif bad == "plan-date":
            connection.execute(
                local_plan.update().values(
                    window_start=date(2026, 10, 18), window_end=date(2026, 10, 18)
                )
            )
        else:
            connection.execute(local_source_unit.update().values(institution_id=SWIFTPASS))
    with pytest.raises(LocalRepositoryError):
        repository.commit(candidate)
    with engine.connect() as connection:
        assert (
            connection.execute(select(func.count()).select_from(local_input_version)).scalar_one()
            == 0
        )


def test_inputs_different_content_same_key_is_rejected_without_overwrite(inputs_case):
    _, repository, _, register = inputs_case
    original = repository.commit(register())
    with pytest.raises(LocalRepositoryError):
        repository.commit(register(amount="99.99"))
    assert repository.read_fixed((original,)).rows[0].record.amount_text == "12.34"


@pytest.mark.parametrize(
    "bad", ["member", "row", "count", "receipt", "raw-corrupt", "expired", "binding"]
)
def test_inputs_read_refuses_corruption_missing_expired_or_incompatible_input(inputs_case, bad):
    engine, repository, authority, register = inputs_case
    receipt = repository.commit(register())
    if bad in ("member", "row", "count"):
        with engine.begin() as connection:
            if bad == "member":
                connection.execute(local_input_member.delete())
            elif bad == "row":
                connection.execute(local_ods_row_version.update().values(amount="99.99"))
            else:
                connection.execute(local_source_attempt.update().values(raw_count=99))
    elif bad == "receipt":
        receipt = replace(receipt, member_sha256="f" * 64)
    elif bad == "raw-corrupt":
        authority.sources[receipt.attempt_id][2].write_bytes(b"synthetic-corruption")
    elif bad == "expired":
        repository._clock = lambda: NOW + timedelta(days=31)
    else:
        repository._current = lambda key: replace(receipt.reuse_key, binding_generation="changed")
    with pytest.raises(LocalRepositoryError):
        repository.read_fixed((receipt,))


def test_inputs_cross_selected_version_conflict_is_rejected(inputs_case):
    engine, repository, _, register = inputs_case
    first = repository.commit(register())
    second = repository.commit(register(day=date(2026, 10, 18), trace="other"))
    with engine.begin() as connection:
        key = connection.execute(
            select(local_ods_row_version.c.candidate_key_digest).where(
                local_ods_row_version.c.attempt_id == first.attempt_id
            )
        ).scalar_one()
        connection.execute(
            local_ods_row_version.update()
            .where(local_ods_row_version.c.attempt_id == second.attempt_id)
            .values(candidate_key_digest=key)
        )
    with pytest.raises(LocalRepositoryError):
        repository.read_fixed((first, second))


def test_inputs_dimensions_keep_composite_mid_and_partial_coverage(inputs_case):
    _, repository, _, register = inputs_case
    first = repository.commit(register())
    second = repository.commit(register(institution=SWIFTPASS))
    third = repository.commit(register(day=date(2026, 10, 18), mid="", trace="empty-mid"))
    scope_filters = filters(DateWindow(date(2026, 10, 17), date(2026, 10, 18)))
    scope = LocalDimensionScope(
        LocalReportSpec(scope_filters.window, None, scope_filters.institution_ids, scope_filters),
        (first, second, third),
    )
    options = repository.dimension_options(scope, principal())
    assert not options.complete
    merchants = {o.merchant_key for o in options.options if o.merchant_key is not None}
    assert {(k.institution_id, k.merchant_id) for k in merchants} == {
        (AUB, "0003"),
        (SWIFTPASS, "0003"),
    }
    with pytest.raises(LocalRepositoryError):
        repository.dimension_options(scope, replace(principal(), actor_ref="other-actor"))


def test_inputs_retention_query_protects_snapshot_and_budget_tombstone(inputs_case):
    engine, repository, _, register = inputs_case
    receipt = repository.commit(register())
    repository._clock = lambda: NOW + timedelta(days=31)
    with engine.begin() as connection:
        job_id = connection.execute(select(local_source_attempt.c.job_id)).scalar_one()
        connection.execute(local_job.update().values(state="failed"))
        connection.execute(
            local_report_snapshot.insert().values(
                snapshot_id="synthetic-snapshot",
                job_id=job_id,
                report_id="synthetic-report",
                mode="local_nonformal",
                contract_version="cardbi.local-report-input.v1",
                request_sha256="a" * 64,
                content_sha256="b" * 64,
                state="published",
                model_json={},
                created_at_utc=NOW,
                frozen_at_utc=NOW,
                published_at_utc=NOW,
            )
        )
        connection.execute(
            local_snapshot_input.insert().values(
                snapshot_id="synthetic-snapshot",
                input_version_id=receipt.input_version_id,
                member_sha256=receipt.member_sha256,
                dependencies_sha256="c" * 64,
                dependencies_json=[],
            )
        )
    decision = repository.retention_eligibility()[0]
    assert not decision.eligible and decision.snapshot_ids == ("synthetic-snapshot",)
    assert decision.preserve_launch_tombstones
    with engine.connect() as connection:
        assert (
            connection.execute(select(func.count()).select_from(local_source_attempt)).scalar_one()
            == 1
        )
        assert (
            connection.execute(select(func.count()).select_from(local_source_unit)).scalar_one()
            == 1
        )
