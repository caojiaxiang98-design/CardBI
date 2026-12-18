"""Pure immutable-input gates. No engine creation, SQL execution, or source calls."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import hashlib
import importlib
import importlib.util
from types import SimpleNamespace
from typing import get_type_hints

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.dialects import mysql

from cardbi.contracts.report_facts import FixedInputRow
from cardbi.contracts.report_input import BuildMode, _canonical, _wire
from cardbi.ingestion.card_order2.models import CardOrder2Record
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.contracts.card_order2 import CARD_ORDER2_COLUMN_INDEX
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalCleanupProof,
    LocalDimensionScope,
    LocalLaunchEvent,
    LocalLaunchKind,
    LocalPolicy,
    LocalReportSpec,
    LocalRunContext,
)
from cardbi.local_validation.ports import LocalInputRepository
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.validation_contracts import LocalValidationCandidate
from cardbi.persistence.mapping import map_card_order2_analytical_row
from cardbi.warehouse.inputs import _accepted_digest, _member_digest, validate_fixed_inputs
from tests.helpers.local_validation import NOW, WINDOW, filters, principal, source_evidence
from tests.unit.local_validation.test_ingestion import row


def api():
    assert importlib.util.find_spec("cardbi.local_validation.input_repository") is not None
    return importlib.import_module("cardbi.local_validation.input_repository")


def fixture(*, empty=False):
    evidence = source_evidence()
    reserved = NOW - timedelta(seconds=9)
    proof = LocalCleanupProof(
        evidence.attempt_id, NOW - timedelta(seconds=2), 0, True, True, "9" * 64
    )
    reuse = replace(
        evidence.reuse_key,
        parser_version="card_order2.parser.v2",
        dedup_version="card_order2.dedup.v1",
    )
    contained = LocalLaunchEvent(
        "contained",
        evidence.attempt_id,
        LocalLaunchKind.CONTAINED,
        NOW - timedelta(seconds=7),
        "c" * 64,
        "d" * 64,
    )
    events = (
        LocalLaunchEvent(
            "reserved",
            evidence.attempt_id,
            LocalLaunchKind.RESERVED,
            reserved,
            hashlib.sha256(evidence.attempt_id.encode()).hexdigest(),
        ),
        contained,
        LocalLaunchEvent(
            "resumed",
            evidence.attempt_id,
            LocalLaunchKind.RESUMED,
            NOW - timedelta(seconds=6),
            "e" * 64,
            "d" * 64,
        ),
        LocalLaunchEvent(
            "cleanup",
            evidence.attempt_id,
            LocalLaunchKind.CLEANUP,
            NOW - timedelta(seconds=1),
            hashlib.sha256(_canonical(_wire(proof))).hexdigest(),
            "d" * 64,
            proof,
        ),
    )
    evidence = replace(
        evidence,
        reuse_key=reuse,
        state=LocalAttemptState.EXTRACTED,
        started_at_utc=NOW - timedelta(seconds=8),
        finished_at_utc=NOW - timedelta(seconds=3),
        cleanup=proof,
        launch_event_sha256=hashlib.sha256(_canonical(_wire(contained))).hexdigest(),
        response_sha256="b" * 64,
        raw_sha256="a" * 64,
        raw_size_bytes=100,
        authoritative_count=0 if empty else 2,
        exit_code=0,
        safe_error=None,
    )
    attempt = LocalAttempt(
        evidence.attempt_id,
        "job",
        reuse,
        1,
        LocalAttemptState.LAUNCHED,
        1800,
        principal().actor_ref,
        NOW - timedelta(seconds=10),
        reserved_at_utc=reserved,
        cleanup=proof,
    )
    parsed = parse_card_order2_row(2, row())
    assert isinstance(parsed, CardOrder2Record)
    records = (
        ()
        if empty
        else (
            map_card_order2_analytical_row(
                parsed,
                CARD_ORDER2_COLUMN_INDEX,
                source_resource_id="card_order2.v1",
                run_id=attempt.attempt_id,
                raw_sha256="a" * 64,
            ),
        )
    )
    candidate = LocalValidationCandidate(
        evidence,
        records,
        "utf-8",
        "f" * 64,
        90,
        0 if empty else 2,
        0 if empty else 2,
        0 if empty else 1,
        0 if empty else 1,
        "c" * 64,
        "d" * 64,
    )
    job = dict(
        job_id="job",
        actor_ref=principal().actor_ref,
        state="running",
        stage="input_committing",
        owner_token="owner",
        fencing_token=7,
        cancel_requested=False,
        lease_expires_at_utc=NOW + timedelta(seconds=30),
    )
    context = LocalRunContext("owner", 7, "correlation", NOW + timedelta(seconds=30), LocalPolicy())
    return candidate, attempt, job, events, context


def test_commit_port_consumes_precommit_candidate():
    assert get_type_hints(LocalInputRepository.commit)["batch"] is LocalValidationCandidate


@pytest.mark.parametrize("empty", [False, True])
def test_receipt_uses_shared_hashes_and_real_transaction_time(empty):
    candidate, *_ = fixture(empty=empty)
    receipt = api()._make_receipt(candidate, NOW)
    assert receipt.accepted_content_sha256 == _accepted_digest(candidate.rows)
    assert receipt.member_sha256 == _member_digest(
        receipt.input_version_id, (r.row_version_id for r in candidate.rows)
    )
    assert receipt.accepted_content_sha256 != candidate.accepted_content_sha256
    assert receipt.member_sha256 != candidate.member_sha256
    assert receipt.committed_at_utc == NOW
    assert (receipt.raw_count, receipt.accepted_count, receipt.duplicate_count) == (
        (0, 0, 0) if empty else (2, 1, 1)
    )
    assert api()._make_receipt(candidate, NOW + timedelta(seconds=1)).input_version_id == (
        receipt.input_version_id
    )


def test_fixed_bundle_has_exact_local_shared_manifest_and_stable_cutoff():
    candidate, *_ = fixture()
    receipt = api()._make_receipt(candidate, NOW)
    selection = api()._selection(receipt)
    member = FixedInputRow(candidate.rows[0], selection, 1, candidate.evidence.finished_at_utc, NOW)
    bundle = api()._assemble_bundle((receipt,), (member,))
    validate_fixed_inputs(bundle)
    assert bundle.manifest.mode is BuildMode.LOCAL_NONFORMAL
    assert bundle.manifest.contract_version == "cardbi.local-report-input.v1"
    assert bundle.manifest.qualification_id is None
    assert bundle.manifest.confirmed_source_timezone is None
    assert bundle.manifest.cutoff_utc == NOW
    assert api()._assemble_bundle((receipt,), (member,)) == bundle


@pytest.mark.parametrize("reverse", [False, True])
def test_assemble_bundle_rejects_cross_selection_conflicting_versions(reverse):
    """Catch removal of the shared cross-selection conflict gate, not _read_one."""
    from cardbi.contracts.report_input import SnapshotContractError

    first, *_ = fixture()
    second_evidence = replace(
        first.evidence,
        attempt_id="synthetic-conflicting-attempt",
        reuse_key=replace(
            first.evidence.reuse_key,
            launch_key=replace(
                first.evidence.reuse_key.launch_key,
                business_date=first.evidence.reuse_key.launch_key.business_date + timedelta(days=1),
            ),
        ),
        raw_sha256="b" * 64,
    )
    parsed = parse_card_order2_row(
        2,
        row(
            **{
                "交易时间": "2026/10/18 0:30",
                "交易金额": "13.34",
            }
        ),
    )
    assert isinstance(parsed, CardOrder2Record)
    second_record = map_card_order2_analytical_row(
        parsed,
        CARD_ORDER2_COLUMN_INDEX,
        source_resource_id="card_order2.v1",
        run_id=second_evidence.attempt_id,
        raw_sha256=second_evidence.raw_sha256,
    )
    second = replace(first, evidence=second_evidence, rows=(second_record,))
    assert first.rows[0].candidate_key_digest == second_record.candidate_key_digest
    assert first.rows[0].canonical_digest != second_record.canonical_digest
    assert first.rows[0].row_version_id != second_record.row_version_id

    receipts, members = [], []
    for batch_id, candidate in enumerate((first, second), start=1):
        # Existing pure receipt generator, NOT commit/authentication authority.
        receipt = api()._make_receipt(candidate, NOW)
        member = FixedInputRow(
            candidate.rows[0],
            api()._selection(receipt),
            batch_id,
            candidate.evidence.finished_at_utc,
            receipt.committed_at_utc,
        )
        standalone = api()._assemble_bundle((receipt,), (member,))
        validate_fixed_inputs(standalone)
        assert standalone.rows == (member,)
        assert len(standalone.manifest.inputs) == 1
        receipts.append(receipt)
        members.append(member)
    assert receipts[0].input_version_id != receipts[1].input_version_id
    if reverse:
        receipts.reverse()
        members.reverse()
    with pytest.raises(SnapshotContractError) as error:
        api()._assemble_bundle(tuple(receipts), tuple(members))
    assert error.value.code == "CONFLICTING_VERSION"


def test_row_codec_preserves_privacy_money_and_original_provenance():
    candidate, attempt, *_ = fixture()
    values = api()._row_values(
        candidate.rows[0], attempt, 27, candidate.evidence.finished_at_utc, NOW
    )
    assert values["system_trace_no"] is None
    assert values["batch_id"] == 27
    assert values["source_timezone"] == "Asia/Shanghai"
    assert api()._restore_record(values) == candidate.rows[0]
    assert "private-order" not in repr(values)
    assert "private-approval" not in repr(values)


def test_actual_mysql_insert_shapes_compile_against_unchanged_local_schema():
    from dataclasses import fields
    from cardbi.local_validation.schema import local_input_version, local_ods_row_version
    from cardbi.local_validation.repository import _reuse_values

    candidate, attempt, *_ = fixture()
    receipt = api()._make_receipt(candidate, NOW)
    values = {f.name: getattr(receipt, f.name) for f in fields(receipt) if f.name != "reuse_key"}
    commands = (
        local_input_version.insert().values(
            **values,
            **_reuse_values(receipt.reuse_key),
            conflict_count=0,
            quarantined_count=0,
            complete=True,
        ),
        local_ods_row_version.insert().values(
            **api()._row_values(
                candidate.rows[0], attempt, 1, candidate.evidence.finished_at_utc, NOW
            )
        ),
    )
    for command in commands:
        compiled = command.compile(dialect=mysql.dialect())
        assert str(compiled).startswith("INSERT INTO local_")
        assert not any(
            word in str(compiled).upper() for word in ("REPLACE INTO", "ON DUPLICATE", "RETURNING")
        )


@pytest.mark.parametrize("empty", [False, True])
def test_base_fixed_bundle_is_accepted_by_current_task6_builder(empty):
    from cardbi.contracts.report_input import DateWindow
    from cardbi.local_validation.report_builder import LocalReportBuilder

    candidate, *_ = fixture(empty=empty)
    receipt = api()._make_receipt(candidate, NOW)
    members = tuple(
        FixedInputRow(record, api()._selection(receipt), 1, candidate.evidence.finished_at_utc, NOW)
        for record in candidate.rows
    )
    bundle = api()._assemble_bundle((receipt,), members)
    key = receipt.reuse_key.launch_key
    selected = replace(
        filters(DateWindow(key.business_date, key.business_date)),
        institution_ids=(key.institution_id,),
    )
    spec = LocalReportSpec(selected.window, None, selected.institution_ids, selected)

    class Reader:
        def read_fixed(self, receipts):
            assert receipts == (receipt,)
            return bundle

    envelope = LocalReportBuilder(Reader()).build(
        (receipt,), spec, generated_at_utc=NOW + timedelta(seconds=1)
    )
    assert envelope.mode is BuildMode.LOCAL_NONFORMAL
    assert envelope.provenance.receipts == (receipt,)
    assert envelope.provenance.qualification_proven is False


def test_valid_durable_lifecycle_gate():
    api()._check_lifecycle(*fixture(), now=NOW, committing=True)


@pytest.mark.parametrize(
    "broken",
    [
        "owner",
        "fence",
        "lease",
        "cancel",
        "stage",
        "attempt-state",
        "cleanup-none",
        "cleanup-old",
        "missing-reserve",
        "missing-contained",
        "missing-resume",
        "missing-cleanup",
        "event-order",
        "process-identity",
        "launch-digest",
        "cleanup-digest",
        "reserve-time",
    ],
)
def test_lifecycle_rejects_stale_or_incomplete_authority(broken):
    candidate, attempt, job, events, context = fixture()
    if broken in ("owner", "fence", "lease", "cancel", "stage"):
        changes = {
            "owner": {"owner_token": "foreign"},
            "fence": {"fencing_token": 8},
            "lease": {"lease_expires_at_utc": NOW},
            "cancel": {"cancel_requested": True},
            "stage": {"stage": "collecting"},
        }[broken]
        job.update(changes)
    elif broken == "attempt-state":
        attempt = replace(attempt, state=LocalAttemptState.UNKNOWN)
    elif broken == "cleanup-none":
        attempt = replace(attempt, cleanup=replace(attempt.cleanup, active_process_count=None))
    elif broken == "cleanup-old":
        attempt = replace(
            attempt, cleanup=replace(attempt.cleanup, checked_at_utc=NOW - timedelta(seconds=10))
        )
    elif broken.startswith("missing-"):
        kind = {
            "missing-reserve": "reserved",
            "missing-contained": "contained",
            "missing-resume": "resumed",
            "missing-cleanup": "cleanup",
        }[broken]
        events = tuple(e for e in events if e.kind.value != kind)
    elif broken == "event-order":
        events = (
            events[0],
            replace(events[1], occurred_at_utc=events[2].occurred_at_utc),
            events[2],
            events[3],
        )
    elif broken == "process-identity":
        events = (*events[:2], replace(events[2], process_identity_sha256="a" * 64), events[3])
    elif broken == "launch-digest":
        candidate = replace(
            candidate, evidence=replace(candidate.evidence, launch_event_sha256="f" * 64)
        )
    elif broken == "cleanup-digest":
        events = (*events[:3], replace(events[3], evidence_sha256="f" * 64))
    else:
        attempt = replace(attempt, reserved_at_utc=NOW)
    with pytest.raises(LocalRepositoryError):
        api()._check_lifecycle(candidate, attempt, job, events, context, now=NOW, committing=True)


@pytest.mark.parametrize("age", [30, 31])
def test_raw_retention_is_not_extended_by_late_input_commit(age):
    candidate, *_ = fixture()
    with pytest.raises(LocalRepositoryError):
        api()._check_candidate(
            candidate,
            candidate.evidence.reuse_key,
            candidate.evidence.finished_at_utc + timedelta(days=age),
        )


def test_current_reuse_binding_and_versions_are_required():
    candidate, *_ = fixture()
    with pytest.raises(LocalRepositoryError):
        api()._check_candidate(
            candidate, replace(candidate.evidence.reuse_key, binding_generation="changed"), NOW
        )


def test_dimensions_report_partial_grid_and_never_infer_blank_mid():
    candidate, *_ = fixture()
    receipt = api()._make_receipt(candidate, NOW)
    record = replace(candidate.rows[0], merchant_id="", merchant_name="not-an-identity")
    member = FixedInputRow(
        record, api()._selection(receipt), 1, candidate.evidence.finished_at_utc, NOW
    )
    scope = LocalDimensionScope(
        LocalReportSpec(WINDOW, None, filters().institution_ids, filters()), (receipt,)
    )
    # Options consume already authenticated members, not source queries or metrics.
    result = api()._options(scope, principal(), (member,))
    assert result.complete is False
    assert result.covered_units == (receipt.reuse_key.launch_key,)
    assert all(item.dimension.value != "merchant" for item in result.options)
    assert {(o.dimension.value, o.value) for o in result.options} >= {
        ("payment_channel_id", "0001"),
        ("owning_channel_id", "0002"),
    }


def test_dimension_ids_use_shared_exact_mapping_and_whitespace_mid_is_absent():
    candidate, *_ = fixture()
    receipt = api()._make_receipt(candidate, NOW)
    scope = LocalDimensionScope(
        LocalReportSpec(WINDOW, None, filters().institution_ids, filters()), (receipt,)
    )
    record = replace(
        candidate.rows[0],
        merchant_id="   ",
        payment_channel_id="1,017.00",
        owning_channel_id="0002.00",
        payment_type_id="0004.00",
    )
    member = FixedInputRow(
        record, api()._selection(receipt), 1, candidate.evidence.finished_at_utc, NOW
    )
    result = api()._options(scope, principal(), (member,))
    assert all(o.dimension.value != "merchant" for o in result.options)
    assert {(o.dimension.value, o.value) for o in result.options} >= {
        ("payment_channel_id", "1017"),
        ("owning_channel_id", "0002"),
        ("payment_type_id", "0004"),
    }


def test_retention_eligibility_is_dependency_closed_and_preserves_tombstones():
    module = api()
    assert not module._retention_decision("input", False, (), (), ()).eligible
    assert not module._retention_decision("input", True, ("published-snapshot",), (), ()).eligible
    assert not module._retention_decision("input", True, (), ("active-job",), ()).eligible
    assert not module._retention_decision("input", True, (), (), ("live-other-input",)).eligible
    eligible = module._retention_decision("input", True, (), (), ())
    assert eligible.eligible
    assert eligible.preserve_launch_tombstones is True


def test_engine_constructor_does_not_connect_and_forbids_non_mysql():
    module = api()
    engine = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
    repository = module.MySqlLocalInputRepository(
        engine,
        source_authority=object(),
        current_reuse_key=lambda _: fixture()[0].evidence.reuse_key,
        worker_context=lambda: fixture()[-1],
        clock=lambda: NOW,
    )
    assert repository is not None
    with pytest.raises(LocalRepositoryError):
        module.MySqlLocalInputRepository(
            SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
            source_authority=object(),
            current_reuse_key=lambda _: fixture()[0].evidence.reuse_key,
            worker_context=lambda: fixture()[-1],
            clock=lambda: NOW,
        )


class _GateEngine:
    dialect = SimpleNamespace(name="mysql")

    def __init__(self):
        self.log = []

    @contextmanager
    def begin(self):
        self.log.append("begin")
        try:
            yield self
        except BaseException:
            self.log.append("rollback")
            raise
        else:
            self.log.append("commit")

    @contextmanager
    def connect(self):
        self.log.append("readback")
        yield self

    def execute(self, statement):
        assert "local_event" in str(statement) and "FOR UPDATE" in str(statement)
        return SimpleNamespace(first=lambda: ("queue-gate",))


def _repository(engine, authority, batch, context, **kwargs):
    return api().MySqlLocalInputRepository(
        engine,
        source_authority=authority,
        current_reuse_key=lambda _: batch.evidence.reuse_key,
        worker_context=lambda: context,
        clock=lambda: NOW,
        **kwargs,
    )


def test_commit_collision_read_is_nonlocking_under_queue_gate_and_still_refuses_conflict(
    monkeypatch,
):
    batch, attempt, _, _, context = fixture()
    collision_sql = []

    class Authority:
        @contextmanager
        def hold(self, received):
            assert received == attempt
            yield batch

    class CollisionEngine(_GateEngine):
        def execute(self, statement):
            sql = str(statement.compile(dialect=mysql.dialect()))
            assert sql.startswith("SELECT"), "collision must reject before any INSERT/UPDATE"
            if "local_event" in sql:
                assert "FOR UPDATE" in sql
                self.log.append("queue-gate")
                return SimpleNamespace(first=lambda: ("queue-gate",))
            assert "queue-gate" in self.log, "input reads must follow transaction serialization"
            if "local_input_version" in sql or "max(" in sql:
                return SimpleNamespace(scalar_one_or_none=lambda: None)
            if "local_source_unit" in sql:
                assert "FOR UPDATE" in sql, "mutable source latch must remain locked"
                self.log.append("source-latch")
                return SimpleNamespace(
                    mappings=lambda: SimpleNamespace(
                        one=lambda: {
                            "active_attempt_id": attempt.attempt_id,
                        }
                    )
                )
            assert "local_ods_row_version" in sql and "candidate_key_digest IN" in sql
            collision_sql.append(sql)
            self.log.append("collision")
            return SimpleNamespace(first=lambda: (batch.rows[0].row_version_id,))

    engine = CollisionEngine()
    repository = _repository(engine, Authority(), batch, context)
    monkeypatch.setattr(repository, "lookup_attempt", lambda _: attempt)

    def lifecycle(*args, **kwargs):
        assert engine.log == ["begin", "queue-gate"]
        return attempt

    # Durable lifecycle decoding is covered separately; execute the actual
    # commit closure and accepted transaction runner, not a copied SQL builder.
    monkeypatch.setattr(repository, "_lifecycle", lifecycle)
    with pytest.raises(LocalRepositoryError) as error:
        repository.commit(batch)
    assert error.value.code.value == "QUALITY_FAILED"
    assert engine.log == ["begin", "queue-gate", "source-latch", "collision", "rollback"]
    assert len(collision_sql) == 1
    assert "FOR UPDATE" not in collision_sql[0], (
        "immutable ODS read must work with SELECT+INSERT only"
    )


@pytest.mark.parametrize("number", [1205, 1213])
def test_input_runner_rolls_back_before_bounded_retry_with_stable_identity(number):
    from cardbi.local_validation.repository import _new_id

    batch, _, _, _, context = fixture()
    engine = _GateEngine()
    repository = _repository(
        engine, object(), batch, context, sleeper=lambda _: engine.log.append("backoff")
    )
    identities = []

    def operation(_):
        identities.append(_new_id())
        if len(identities) == 1:
            raise OperationalError("synthetic", None, Exception(number, "private-driver-data"))
        return api()._make_receipt(batch, NOW)

    result = repository._ledger._write(operation, lambda _: None)
    assert result.attempt_id == batch.evidence.attempt_id
    assert engine.log == ["begin", "rollback", "backoff", "begin", "commit"]
    assert len(identities) == 2 and identities[0] == identities[1]


@pytest.mark.parametrize("number", [2013, 1305])
@pytest.mark.parametrize("durable", [False, True])
def test_input_runner_unknown_ack_reads_once_and_never_replays(number, durable):
    batch, _, _, _, context = fixture()
    engine = _GateEngine()
    repository = _repository(engine, object(), batch, context)
    receipt = api()._make_receipt(batch, NOW)

    def operation(_):
        raise OperationalError("synthetic", None, Exception(number, "private-connection-data"))

    if durable:
        assert repository._ledger._write(operation, lambda _: receipt) == receipt
    else:
        with pytest.raises(LocalRepositoryError) as error:
            repository._ledger._write(operation, lambda _: None)
        assert str(error.value) == "COMMIT_UNKNOWN"
    assert engine.log == ["begin", "rollback", "readback"]


def test_input_runner_permission_error_does_not_retry_or_blind_readback():
    batch, _, _, _, context = fixture()
    engine = _GateEngine()
    repository = _repository(engine, object(), batch, context)

    def denied(_):
        raise OperationalError("synthetic", None, Exception(1142, "private-dsn-data"))

    with pytest.raises(LocalRepositoryError) as error:
        repository._ledger._write(denied, lambda _: None)
    assert str(error.value) == "UNAUTHORIZED"
    assert engine.log == ["begin", "rollback"]


@pytest.mark.parametrize("changed", [False, True])
def test_commit_holds_source_authority_through_transaction_and_compares_candidate(
    monkeypatch, changed
):
    batch, attempt, _, _, context = fixture()
    active = []

    class Authority:
        @contextmanager
        def hold(self, received):
            assert received == attempt
            active.append(True)
            try:
                yield replace(batch, member_sha256="e" * 64) if changed else batch
            finally:
                active.pop()

    repository = _repository(_GateEngine(), Authority(), batch, context)
    monkeypatch.setattr(repository, "lookup_attempt", lambda _: attempt)

    def write(operation, recover):
        assert active == [True]
        assert not changed, "unmatched candidate reached write transaction"
        return api()._make_receipt(batch, NOW)

    monkeypatch.setattr(repository._ledger, "_write", write)
    if changed:
        with pytest.raises(LocalRepositoryError):
            repository.commit(batch)
    else:
        assert repository.commit(batch).attempt_id == attempt.attempt_id
    assert not active


def test_authority_context_rechecks_current_binding_before_candidate_escapes():
    batch, attempt, _, _, context = fixture()

    class Authority:
        @contextmanager
        def hold(self, _):
            yield batch

    repository = _repository(_GateEngine(), Authority(), batch, context)
    with pytest.raises(LocalRepositoryError):
        with repository._authenticated(attempt):
            repository._current = lambda _: replace(
                batch.evidence.reuse_key, binding_generation="changed-during-read"
            )
