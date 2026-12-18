"""Offline adapter models/SQL recorders, never native source or SQL proof."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
import importlib
from types import SimpleNamespace

import pytest

from cardbi.contracts.report_input import DateWindow, SnapshotContractError
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.dashboard.contracts import DashboardScope
from tests.helpers.local_validation import principal
from tests.unit.local_validation.test_report_builder import fixture, GENERATED


def api():
    assert importlib.util.find_spec("cardbi.local_validation.dashboard.build_inputs"), (
        "adapter missing"
    )
    return importlib.import_module("cardbi.local_validation.dashboard.build_inputs")


def model(monkeypatch, days=(17, 18), empty=False):
    module = api()
    from cardbi.local_validation.source_authority import (
        RecordedLocalInputSourceAuthority,
        PinnedLocalCandidate,
    )

    bundle, receipts = fixture(days=days, empty=empty)
    events, groups = [], []
    state = SimpleNamespace(actor=principal(), now=GENERATED, changed=False)
    by_attempt = {r.attempt_id: r for r in receipts}

    class Authority(RecordedLocalInputSourceAuthority):
        @contextmanager
        def hold_pinned(self, attempt, *, retention_limit=None):
            receipt = by_attempt[attempt]
            events.append(("open", attempt))
            candidate = SimpleNamespace(
                evidence=SimpleNamespace(
                    finished_at_utc=receipt.committed_at_utc
                    - timedelta(seconds=getattr(state, "raw_age", 0)),
                    reuse_key=receipt.reuse_key,
                    attempt_id=attempt,
                )
            )
            pin = PinnedLocalCandidate(candidate, lambda: events.append(("identity", attempt)))
            try:
                if retention_limit is not None:
                    retention_limit(candidate.evidence.finished_at_utc + timedelta(days=30))
                yield pin
            finally:
                pin._active = False
                events.append(("close", attempt))

    @contextmanager
    def connect():
        group = []
        groups.append(group)
        yield SimpleNamespace(group=group)

    def read(connection, receipt, candidate):
        connection.group.append(receipt.input_version_id)
        return [r for r in bundle.rows if r.selection.input_version_id == receipt.input_version_id]

    repo = SimpleNamespace(
        _authority=Authority.__new__(Authority),
        _engine=SimpleNamespace(connect=connect),
        _ledger=SimpleNamespace(_attempt=lambda connection, attempt: attempt),
        _clock=lambda: state.now,
        _current=lambda key: replace(
            receipts[0].reuse_key,
            launch_key=key,
            binding_generation="changed"
            if state.changed
            else receipts[0].reuse_key.binding_generation,
        ),
        _read_one=read,
    )
    monkeypatch.setattr(
        module, "qualify_membership_shape", lambda connection: events.append(("shape", None))
    )
    monkeypatch.setattr(
        module, "_check_candidate", lambda *args: None
    )  # explicit synthetic boundary
    monkeypatch.setattr(
        module,
        "attest_metadata",
        lambda repo, conn, receipt, actual, proof: events.append(
            ("endpoint", (receipt.input_version_id, proof.count, proof.last_identity))
        ),
    )
    authority = module.DashboardFixedInputAuthority(
        repo, reauthorize=lambda actor: state.actor, clock=lambda: state.now
    )
    scope = DashboardScope(
        DateWindow(date(2026, 10, min(days)), date(2026, 10, max(days))),
        None,
        principal().institution_ids,
    )
    return module, authority, repo, bundle, receipts, scope, state, events, groups


def test_62_units_pin_all_native_capabilities_in_14_unit_chunks(monkeypatch):
    module, authority, repo, _, receipts, scope, state, events, groups = model(
        monkeypatch, tuple(range(1, 32)), empty=True
    )
    with authority.hold_exact(scope, receipts, principal(), None) as held:
        assert len(held.receipts) == 62 and len(held.bundle.manifest.inputs) == 62
        assert held.bundle.manifest.cutoff_utc == max(r.committed_at_utc for r in receipts)
        assert [len(g) for g in groups] == [14, 14, 14, 14, 6]
        held.attest(object())
        held.before_commit()
        assert not any(kind == "close" for kind, _ in events)
    assert sum(kind == "close" for kind, _ in events) == 62
    with pytest.raises((LocalRepositoryError, SnapshotContractError)):
        held.before_commit()


def test_same_pins_reach_real_writer_and_no_reselection(monkeypatch):
    _, authority, _, _, receipts, scope, _, events, _ = model(monkeypatch)
    from cardbi.local_validation.dashboard import publication_contracts as pc
    from cardbi.local_validation.dashboard.dataset import build_dataset
    from cardbi.local_validation.dashboard.dataset_repository import DashboardDatasetWriter
    from tests.unit.local_validation.dashboard.test_dataset_publication import MemoryStore

    with authority.hold_exact(scope, receipts, principal(), None) as held:
        dataset = build_dataset(held.bundle, scope, "a" * 64)
        context = pc.DashboardWriteContext(
            "build", principal(), "owner", 1, 0, held.receipts, GENERATED + timedelta(hours=1)
        )
        store = MemoryStore(pc, context, dataset)
        store.native = object()  # explicit fake SQL transport; metadata spy above
        writer = DashboardDatasetWriter(
            store,
            inputs=held.publication_inputs,
            context=lambda: context,
            clock=lambda: GENERATED,
            reauthorize=lambda actor: actor,
        )
        assert writer.publish(dataset, 0).snapshot_id == dataset.snapshot_id
        assert sum(kind == "open" for kind, _ in events) == len(receipts)
        assert not any(kind == "close" for kind, _ in events)


@pytest.mark.parametrize("change", ["scope", "dependencies", "reuse", "revocation"])
def test_exact_hold_rejects_drift_without_source_retry(monkeypatch, change):
    _, authority, _, _, receipts, scope, state, _, _ = model(monkeypatch)
    from cardbi.contracts.report_input import DependencyVersion

    if change == "scope":
        receipts = receipts[:-1]
    deps = (DependencyVersion("forged", "v1", "a" * 64),) if change == "dependencies" else None
    with pytest.raises((LocalRepositoryError, SnapshotContractError)):
        with authority.hold_exact(scope, receipts, principal(), deps) as held:
            if change == "reuse":
                state.changed = True
            elif change == "revocation":
                state.actor = replace(principal(), institution_ids=principal().institution_ids[:1])
            held.before_commit()


@pytest.mark.parametrize("change", [None, "tie", "incomplete", "reuse", "revoked"])
def test_initial_selection_exact_cutoff_latest_no_fallback(monkeypatch, change):
    module = api()
    _, receipts = fixture()
    scope = DashboardScope(
        DateWindow(date(2026, 10, 17), date(2026, 10, 18)), None, principal().institution_ids
    )
    calls, clock_reads, receipt_reads = [], [], []

    class Result:
        def __init__(self, row):
            self.row = row

        def mappings(self):
            return self

        def all(self):
            if change == "tie":
                return [self.row, dict(self.row)]
            if change == "incomplete":
                return [
                    self.row,
                    dict(
                        self.row,
                        complete=True,
                        committed_at_utc=self.row["committed_at_utc"] - timedelta(seconds=1),
                    ),
                ]
            return [self.row]

    class Connection:
        def execute(self, query):
            calls.append(query)
            assert query._limit_clause.value == 2 and query._order_by_clauses
            values = query.compile().params.values()
            assert GENERATED in values
            sql = str(query)
            assert all(
                "local_input_version." + field in sql
                for field in ("mode", "source", "institution_id", "business_date")
            )
            assert "committed_at_utc <=" in sql and "committed_at_utc DESC" in sql
            receipt = receipts[len(calls) - 1]
            return Result(
                dict(
                    input_version_id=receipt.input_version_id,
                    committed_at_utc=receipt.committed_at_utc,
                    complete=change != "incomplete",
                    conflict_count=0,
                    quarantined_count=0,
                )
            )

    @contextmanager
    def connect():
        yield Connection()

    by_id = {r.input_version_id: r for r in receipts}

    def receipt_read(conn, identity):
        receipt_reads.append(identity)
        return by_id[identity]

    def cutoff():
        clock_reads.append(True)
        return GENERATED + timedelta(seconds=len(clock_reads) - 1)

    repo = SimpleNamespace(
        _engine=SimpleNamespace(connect=connect),
        _clock=lambda: GENERATED,
        _ledger=SimpleNamespace(_receipt=receipt_read),
        _current=lambda key: replace(
            receipts[0].reuse_key,
            launch_key=key,
            binding_generation="changed"
            if change == "reuse"
            else receipts[0].reuse_key.binding_generation,
        ),
    )
    actor = (
        replace(principal(), institution_ids=principal().institution_ids[:1])
        if change == "revoked"
        else principal()
    )
    selection = module.MySqlDashboardInitialSelection(
        repo, clock=cutoff, reauthorize=lambda prior: actor
    )
    if change:
        with pytest.raises((LocalRepositoryError, SnapshotContractError)):
            selection.select(scope, principal())
        if change == "revoked":
            assert calls == []
        if change in ("tie", "incomplete", "revoked"):
            assert receipt_reads == []  # no older-candidate fallback
    else:
        assert set(selection.select(scope, principal())) == set(receipts)
        assert len(calls) == 4
        assert len(clock_reads) == 1 and len(receipt_reads) == 4


def test_freeze_retention_references_are_build_ids_not_snapshot_ids():
    from cardbi.local_validation.input_repository import _retention_decision

    decision = _retention_decision("input", True, (), (), (), ("frozen-build",))
    assert not decision.eligible
    assert decision.snapshot_ids == () and decision.dashboard_build_ids == ("frozen-build",)


@pytest.mark.parametrize(
    "freeze", ["known", "unknown", "absent", "header-unknown", "dependency-unknown"]
)
def test_retention_reads_freeze_domain_before_any_candidate_and_unknown_retains(freeze):
    from cardbi.local_validation.input_repository import MySqlLocalInputRepository

    class Values(list):
        def all(self):
            return list(self)

    class Result:
        def __init__(self, values):
            self.values = values

        def mappings(self):
            return self

        def all(self):
            return self.values

        def scalars(self):
            return Values(self.values)

    queries = []

    class Connection:
        def execute(self, statement):
            sql = str(statement)
            queries.append(sql)
            if "FROM local_input_version" in sql:
                return Result(
                    [
                        dict(
                            input_version_id="input",
                            attempt_id="attempt",
                            committed_at_utc=GENERATED - timedelta(days=40),
                        )
                    ]
                )
            if "FROM local_dashboard_build_input" in sql:
                if freeze == "unknown":
                    raise RuntimeError("freeze schema inaccessible")
                return Result(["freeze-build"] if freeze == "known" else [])
            if "FROM local_dashboard_build_freeze" in sql and freeze == "header-unknown":
                raise RuntimeError("freeze header inaccessible")
            if "FROM local_dashboard_build_dependency" in sql and freeze == "dependency-unknown":
                raise RuntimeError("freeze dependency inaccessible")
            return Result([])

    @contextmanager
    def connect():
        yield Connection()

    repo = MySqlLocalInputRepository(
        SimpleNamespace(dialect=SimpleNamespace(name="mysql"), connect=connect),
        source_authority=object(),
        current_reuse_key=lambda key: None,
        worker_context=lambda: None,
        clock=lambda: GENERATED,
    )
    (result,) = repo.retention_eligibility()
    assert result.snapshot_ids == ()
    assert result.dashboard_build_ids == (("freeze-build",) if freeze == "known" else ())
    assert result.eligible is (freeze == "absent")
    if freeze in ("header-unknown", "dependency-unknown"):
        assert not any("local_dashboard_build_input" in query for query in queries)
        assert any("local_dashboard_build_freeze" in query for query in queries)
    else:
        assert any("local_dashboard_build_input" in query for query in queries)


def test_comparison_union_and_frozen_dependencies_reopen_only_exact_receipts(monkeypatch):
    _, authority, _, _, receipts, scope, _, events, _ = model(monkeypatch, (1, 2, 3, 4), empty=True)
    scope = replace(
        scope,
        window=DateWindow(date(2026, 10, 3), date(2026, 10, 4)),
        comparison_window=DateWindow(date(2026, 10, 1), date(2026, 10, 2)),
    )
    with authority.hold_exact(scope, receipts, principal(), None) as first:
        dependencies = first.bundle.manifest.dependencies
        expected = first.receipts
    with authority.hold_exact(
        scope, tuple(reversed(receipts)), principal(), dependencies
    ) as recovery:
        assert recovery.receipts == expected
        assert recovery.bundle.manifest.dependencies == dependencies
    assert sum(kind == "open" for kind, _ in events) == 16


def test_dependency_change_during_preparation_rejects_before_freeze(monkeypatch):
    module, authority, repo, _, receipts, scope, _, events, _ = model(monkeypatch)
    from cardbi.contracts.report_input import DependencyVersion

    original = repo._read_one

    def changed(*args):
        monkeypatch.setattr(
            module, "metric_dependencies", lambda: (DependencyVersion("changed", "v2", "e" * 64),)
        )
        return original(*args)

    repo._read_one = changed
    with pytest.raises(LocalRepositoryError):
        with authority.hold_exact(scope, receipts, principal(), None):
            pytest.fail("drifted dependency was frozen")
    assert sum(kind == "open" for kind, _ in events) == sum(kind == "close" for kind, _ in events)


def test_closed_hold_cannot_be_reused_and_mismatched_context_never_reopens(monkeypatch):
    _, authority, _, _, receipts, scope, _, events, _ = model(monkeypatch)
    from cardbi.local_validation.dashboard.publication_contracts import DashboardWriteContext
    from cardbi.local_validation.dashboard.dataset import build_dataset

    with authority.hold_exact(scope, receipts, principal(), None) as held:
        dataset = build_dataset(held.bundle, scope, "a" * 64)
        context = DashboardWriteContext(
            "build", principal(), "owner", 1, 0, held.receipts[:-1], GENERATED + timedelta(hours=1)
        )
        with pytest.raises(LocalRepositoryError):
            with held.publication_inputs.hold(context, dataset):
                pytest.fail("different fixed receipt set accepted")
    with pytest.raises(LocalRepositoryError):
        with held.publication_inputs.hold(context, dataset):
            pytest.fail("closed native capability reused")
    assert sum(kind == "open" for kind, _ in events) == len(receipts)


def test_consumer_failure_is_not_replaced_by_revocation_on_exit(monkeypatch):
    _, authority, _, _, receipts, scope, state, _, _ = model(monkeypatch)
    with pytest.raises(RuntimeError, match="consumer"):
        with authority.hold_exact(scope, receipts, principal(), None):
            state.changed = True
            raise RuntimeError("consumer")


@pytest.mark.parametrize("phase", ["prepare", "attest", "before_commit"])
def test_infrastructure_errors_map_to_core_closed_errors_but_consumer_is_preserved(
    monkeypatch, phase
):
    module, authority, repo, _, receipts, scope, _, _, _ = model(monkeypatch)
    from sqlalchemy.exc import SQLAlchemyError
    from cardbi.local_validation.ingestion import LocalValidationError
    from cardbi.local_validation.contracts import LocalErrorCode

    def denied(*args):
        raise (
            LocalValidationError(LocalErrorCode.SOURCE_INCOMPLETE)
            if phase == "prepare"
            else SQLAlchemyError("private transport")
        )

    if phase == "prepare":
        repo._read_one = denied
    elif phase == "attest":
        monkeypatch.setattr(module, "attest_metadata", denied)
    with pytest.raises(LocalRepositoryError) as failure:
        with authority.hold_exact(scope, receipts, principal(), None) as held:
            if phase == "before_commit":
                held._pins[0]._identity = denied
                held.before_commit()
            else:
                held.attest(object())
    assert str(failure.value) == "SOURCE_INCOMPLETE"


def test_native_consumer_exception_object_is_never_normalized(monkeypatch):
    _, authority, _, _, receipts, scope, _, _, _ = model(monkeypatch)
    from cardbi.local_validation.ingestion import LocalValidationError
    from cardbi.local_validation.contracts import LocalErrorCode

    original = LocalValidationError(LocalErrorCode.SOURCE_FAILED)
    with pytest.raises(LocalValidationError) as caught:
        with authority.hold_exact(scope, receipts, principal(), None):
            raise original
    assert caught.value is original


@pytest.mark.parametrize(
    "empty,change", [(False, None), (False, "tail"), (True, "first"), (False, "order")]
)
def test_concrete_adapter_preserves_r3_native_call_path_and_short_gate(
    tmp_path, monkeypatch, empty, change
):
    """Reuse actual conversion/parser/_read_one/OS-pin recorder; no child or SQL.

    Only record lookup/ACL/schema catalog and SQL transport are synthetic seams,
    as in the independently reviewed R3 fixture. No source rebuild is stubbed.
    """
    import os

    if os.name != "nt":
        pytest.skip("actual no-write/no-delete Windows synthetic file holds")
    module = api()
    from cardbi.local_validation.dashboard import input_holds as legacy
    from tests.unit.local_validation.dashboard.test_pinned_authority import (
        test_concrete_publication_path_has_zero_expensive_work_after_build_lock as concrete,
    )

    monkeypatch.setattr(module, "qualify_membership_shape", lambda conn: None)

    def provider(repository):
        authority = module.DashboardFixedInputAuthority(
            repository, reauthorize=lambda actor: actor, clock=repository._clock
        )

        @contextmanager
        def hold(context, dataset):
            with authority.hold_exact(
                dataset.scope, context.receipts, context.actor, None
            ) as fixed:
                with fixed.publication_inputs.hold(context, dataset) as pinned:
                    yield pinned

        return SimpleNamespace(hold=hold)

    monkeypatch.setattr(legacy, "DashboardInputHoldProvider", provider)
    concrete(tmp_path, monkeypatch, empty, change)


def test_revocation_during_native_preparation_stops_before_sql_fact_load(monkeypatch):
    _, authority, repo, _, receipts, scope, state, _, _ = model(monkeypatch)
    original = repo._authority.hold_pinned
    reads = []
    original_read = repo._read_one

    def read(*args):
        reads.append(True)
        return original_read(*args)

    @contextmanager
    def revoked(attempt, *, retention_limit=None):
        with original(attempt, retention_limit=retention_limit) as pin:
            state.actor = replace(principal(), institution_ids=principal().institution_ids[:1])
            yield pin

    repo._authority.hold_pinned = revoked
    repo._read_one = read
    with pytest.raises(LocalRepositoryError):
        with authority.hold_exact(scope, receipts, principal(), None):
            pytest.fail("revoked authority yielded facts")
    assert reads == []
