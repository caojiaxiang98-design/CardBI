"""Real repository codecs/SQL assembly with recorders, never MySQL evidence."""

from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import DBAPIError

from cardbi.local_validation.dashboard.build_contracts import (
    BuildRequest,
    FrozenBuild,
    FreezeNotCommitted,
)
from cardbi.local_validation.dashboard.build_repository import MySqlDashboardBuildRepository
from cardbi.local_validation.dashboard.publication_contracts import (
    CommitUnknown,
    input_receipt_digest,
)
from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.repository import LocalRepositoryError
from tests.unit.local_validation.dashboard.test_dataset_publication import setup


def frozen_case():
    _, _, dataset, context, storage, _, clock, *_ = setup()
    frozen = FrozenBuild(
        context.build_id,
        context.actor.actor_ref,
        dataset.scope,
        BuildRequest(dataset.scope).digest(context.actor.actor_ref),
        context.receipts,
        dataset.manifest.dependencies,
        dataset.manifest.cutoff_utc,
        0,
        clock.now,
        1,
    )
    record = replace(storage.builds[context.build_id], payload_sha256=frozen.payload_sha256)
    repo = MySqlDashboardBuildRepository(
        SimpleNamespace(), clock=lambda: clock.now, reauthorize=lambda a: a
    )
    header = dict(
        build_id=record.build_id,
        freeze_version="cardbi.dashboard-build-freeze.v1",
        request_sha256=frozen.request_sha256,
        planned_snapshot_id=frozen.snapshot_id,
        payload_sha256=frozen.payload_sha256,
        expected_generation=0,
        input_count=len(frozen.receipts),
        dependency_count=len(frozen.dependencies),
        bucket_count=0,
        source_time_state="timezone_unconfirmed",
        cutoff_utc=frozen.cutoff_utc,
        frozen_at_utc=frozen.frozen_at_utc,
        frozen_by_fence=1,
    )
    return repo, frozen, record, header, context, clock


class Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def one_or_none(self):
        assert len(self.rows) <= 1
        return self.rows[0] if self.rows else None


@pytest.mark.parametrize("mismatch", [None, "institution_id", "source", "business_date"])
def test_frozen_codec_compares_independent_native_receipt_identity(mismatch):
    repo, frozen, record, header, _, _ = frozen_case()
    inputs = []
    for receipt in frozen.receipts:
        key = receipt.reuse_key
        launch = key.launch_key
        native = dict(
            input_version_id=receipt.input_version_id,
            receipt_id=receipt.receipt_id,
            attempt_id=receipt.attempt_id,
            mode=launch.mode.value,
            source=launch.source,
            institution_id=launch.institution_id,
            business_date=launch.business_date,
            binding_generation=key.binding_generation,
            artifact_sha256=key.artifact_sha256,
            capability_sha256=key.capability_sha256,
            parser_version=key.parser_version,
            dedup_version=key.dedup_version,
            raw_sha256=receipt.raw_sha256,
            accepted_content_sha256=receipt.accepted_content_sha256,
            member_sha256=receipt.member_sha256,
            committed_at_utc=receipt.committed_at_utc,
            raw_count=receipt.raw_count,
            accepted_count=receipt.accepted_count,
            duplicate_count=receipt.duplicate_count,
            complete=True,
            conflict_count=0,
            quarantined_count=0,
        )
        if not inputs and mismatch:
            if mismatch == "business_date":
                from datetime import timedelta

                native[mismatch] += timedelta(days=1)
            else:
                native[mismatch] = "unapproved"
        row = dict(
            build_id=record.build_id,
            input_version_id=receipt.input_version_id,
            source=launch.source,
            institution_id=launch.institution_id,
            business_date=launch.business_date,
            receipt_id=receipt.receipt_id,
            receipt_sha256=input_receipt_digest(receipt),
        )
        row.update(("native_" + k, v) for k, v in native.items())
        # All native schema fields are projected explicitly, even those unused
        # by the receipt codec; extra fields cannot shadow frozen unit columns.
        from cardbi.local_validation.schema import local_input_version

        for column in local_input_version.c:
            row.setdefault("native_" + column.name, None)
        inputs.append(row)

    class Connection:
        def execute(self, statement):
            if "JOIN local_input_version" in str(statement):
                columns = statement.selected_columns.keys()
                assert "native_institution_id" in columns and "native_source" in columns
                assert statement._limit_clause.value == 63
                return Result(inputs)
            table = statement.get_final_froms()[0].name
            if table.endswith("build_freeze"):
                return Result([header])
            assert table.endswith("build_dependency") and statement._limit_clause.value == 33
            return Result(
                [dict(kind=d.kind, version=d.version, sha256=d.sha256) for d in frozen.dependencies]
            )

    if mismatch:
        with pytest.raises((LocalRepositoryError, SnapshotContractError)):
            repo._frozen(Connection(), record)
    else:
        assert repo._frozen(Connection(), record) == frozen


@pytest.mark.parametrize("mutation", ["owner", "fence", "state", "expiry", "actor"])
def test_live_claim_fences_changed_or_expired_owners(monkeypatch, mutation):
    repo, _, record, _, _, clock = frozen_case()
    changes = dict(
        owner="rival", fence=record.fence + 1, state="failed", expiry=clock.now, actor="rival-actor"
    )
    key = {"expiry": "lease_expires_at_utc", "actor": "actor_ref"}.get(mutation, mutation)
    monkeypatch.setattr(
        repo, "_read", lambda *args, **kwargs: replace(record, **{key: changes[mutation]})
    )
    with pytest.raises(Exception):
        repo._live(SimpleNamespace(), record)


def test_unknown_commit_invalidates_and_never_reexecutes_dml():
    calls = []

    class Connection:
        dialect = SimpleNamespace(name="mysql")

        def begin(self):
            def commit():
                calls.append("commit")
                raise DBAPIError(None, None, RuntimeError("synthetic lost ack"))

            return SimpleNamespace(commit=commit, rollback=lambda: calls.append("rollback"))

        def invalidate(self):
            calls.append("invalidate")

    class Engine:
        @contextmanager
        def connect(self):
            calls.append("connect")
            yield Connection()

    repo = MySqlDashboardBuildRepository(Engine(), clock=lambda: None, reauthorize=lambda a: a)
    with pytest.raises(CommitUnknown):
        with repo._transaction(write=True):
            calls.append("one-DML")
    assert calls == ["connect", "one-DML", "commit", "invalidate"]


def test_midtransaction_exception_rolls_back_the_whole_freeze():
    calls = []

    class Engine:
        @contextmanager
        def connect(self):
            yield SimpleNamespace(
                dialect=SimpleNamespace(name="mysql"),
                begin=lambda: SimpleNamespace(
                    commit=lambda: calls.append("commit"), rollback=lambda: calls.append("rollback")
                ),
            )

    repo = MySqlDashboardBuildRepository(Engine(), clock=lambda: None, reauthorize=lambda a: a)
    with pytest.raises(RuntimeError):
        with repo._transaction(write=True):
            calls.extend(["header-insert", "child-insert"])
            raise RuntimeError("synthetic freeze failure")
    assert calls == ["header-insert", "child-insert", "rollback"]


@pytest.mark.parametrize("committed", [False, True])
def test_ambiguous_freeze_reads_original_without_reinserting(monkeypatch, committed):
    repo, original, record, _, context, clock = frozen_case()
    record = replace(record, payload_sha256=original.request_sha256)
    state = SimpleNamespace(frozen=None, record=record, inserts=0, connections=0)

    @contextmanager
    def transaction(*, write=False):
        state.connections += 1
        yield SimpleNamespace()
        if write:
            if not committed:
                state.frozen = None
                state.record = record
            raise CommitUnknown()

    def insert(connection, current, frozen, held):
        state.inserts += 1
        state.frozen = frozen
        state.record = replace(current, payload_sha256=frozen.payload_sha256)

    monkeypatch.setattr(repo, "_transaction", transaction)
    monkeypatch.setattr(repo, "_live", lambda *a: state.record)
    monkeypatch.setattr(repo, "_read", lambda *a, **k: state.record)
    monkeypatch.setattr(repo, "_frozen", lambda *a: state.frozen)
    monkeypatch.setattr(repo, "_generation", lambda *a: 0)
    monkeypatch.setattr(repo, "_insert_freeze", insert)
    _, _, _, _, _, inputs, *_ = setup()
    held = SimpleNamespace(
        receipts=context.receipts, bundle=inputs.bundle, valid_until=context.expires_at_utc
    )
    if committed:
        result = repo.freeze(record, context.actor, held)
        assert result == state.frozen
    else:
        with pytest.raises(FreezeNotCommitted):
            repo.freeze(record, context.actor, held)
    assert state.inserts == 1 and state.connections == 2


@pytest.mark.parametrize("frozen_phase", [False, True])
def test_real_request_comparison_survives_payload_transition(frozen_phase):
    repo, frozen, record, header, context, _ = frozen_case()
    request = BuildRequest(record.scope)
    if not frozen_phase:
        record = replace(record, payload_sha256=frozen.request_sha256)

    class Connection:
        def execute(self, query):
            return Result([header] if frozen_phase else [])

    repo._match_request(Connection(), record, request)
    other = BuildRequest(replace(record.scope, institution_ids=(record.scope.institution_ids[0],)))
    with pytest.raises(LocalRepositoryError):
        repo._match_request(Connection(), record, other)


def test_freeze_dml_attests_before_inserts_and_shortens_expiry():
    repo, frozen, record, _, _, clock = frozen_case()
    record = replace(record, payload_sha256=frozen.request_sha256)
    events = []
    valid = clock.now + __import__("datetime").timedelta(minutes=1)
    held = SimpleNamespace(
        valid_until=valid,
        attest=lambda c: events.append("attest"),
        before_commit=lambda: events.append("before-commit"),
    )

    class Connection:
        def execute(self, statement, parameters=None):
            assert not statement.is_select
            events.append(statement.table.name)
            if statement.is_update:
                assert statement.compile().params["expires_at_utc"] == valid
            return SimpleNamespace(rowcount=1)

    repo._insert_freeze(Connection(), record, frozen, held)
    assert events == [
        "attest",
        "local_dashboard_build_freeze",
        "local_dashboard_build_input",
        "local_dashboard_build_dependency",
        "local_dashboard_build",
        "before-commit",
    ]


@pytest.mark.parametrize("committed", [False, True])
def test_unknown_claim_commit_reads_same_fence_without_new_claim_dml(monkeypatch, committed):
    repo, _, record, _, _, _ = frozen_case()
    original = replace(record, state="queued", owner=None, fence=0, lease_expires_at_utc=None)
    state = SimpleNamespace(row=original, writes=0, reads=0)

    class Connection:
        def execute(self, statement):
            if statement.is_select:
                assert statement._limit_clause.value == 1 and statement._for_update_arg.skip_locked
                return SimpleNamespace(scalar_one_or_none=lambda: record.build_id)
            state.writes += 1
            values = statement.compile().params
            state.row = replace(
                state.row,
                state=values["state"],
                owner=values["lease_owner"],
                fence=values["lease_generation"],
                lease_expires_at_utc=values["lease_expires_at_utc"],
            )
            return SimpleNamespace(rowcount=1)

    @contextmanager
    def tx(*, write=False):
        yield Connection()
        if write:
            if not committed:
                state.row = original
            raise CommitUnknown()
        state.reads += 1

    monkeypatch.setattr(repo, "_transaction", tx)
    monkeypatch.setattr(repo, "_read", lambda *a, **k: state.row)
    if committed:
        claimed = repo.claim("worker")
        assert claimed.owner == "worker" and claimed.fence == 1
    else:
        with pytest.raises(CommitUnknown):
            repo.claim("worker")
    assert state.writes == 1


def test_drain_expired_claim_reports_progress_without_input_work(monkeypatch):
    h = __import__(
        "tests.unit.local_validation.dashboard.test_build_core", fromlist=["harness"]
    ).harness()
    h.store.claim = lambda owner: replace(
        next(iter(h.storage.builds.values())), state="expired", owner=None
    )
    assert h.pump.tick("worker") is True
    assert h.authority.calls == h.selected.calls == 0


def test_freeze_samples_pointer_optimistically_without_inverting_publication_lock_order():
    repo, _, record, *_ = frozen_case()

    class Connection:
        def execute(self, query):
            assert query._for_update_arg is None
            return SimpleNamespace(scalar_one_or_none=lambda: 7)

    assert repo._generation(Connection(), record) == 7


def test_unknown_ack_on_existing_freeze_resolves_original_not_new_template(monkeypatch):
    repo, frozen, record, _, context, _ = frozen_case()

    @contextmanager
    def transaction(*, write=False):
        yield SimpleNamespace()
        if write:
            raise CommitUnknown()

    monkeypatch.setattr(repo, "_transaction", transaction)
    monkeypatch.setattr(repo, "_live", lambda *a: record)
    monkeypatch.setattr(repo, "_read", lambda *a, **k: record)
    monkeypatch.setattr(repo, "_frozen", lambda *a: frozen)
    _, _, _, _, _, inputs, *_ = setup()
    held = SimpleNamespace(
        receipts=context.receipts, bundle=inputs.bundle, valid_until=context.expires_at_utc
    )
    assert repo.freeze(record, context.actor, held) == frozen


@pytest.mark.parametrize("affected", [0, 1])
def test_native_renewal_dml_is_fenced_capped_and_rejects_no_match(monkeypatch, affected):
    from datetime import timedelta

    repo, _, record, _, context, clock = frozen_case()
    bound = clock.now + timedelta(seconds=15)
    updated = replace(record, expires_at_utc=bound, lease_expires_at_utc=bound)
    events = []

    class Connection:
        def execute(self, statement):
            sql = str(statement)
            assert statement.is_update and statement.table.name == "local_dashboard_build"
            assert "lease_owner" in sql and "lease_generation" in sql and "state" in sql
            params = statement.compile().params
            assert params["expires_at_utc"] == params["lease_expires_at_utc"] == bound
            events.append("renew")
            return SimpleNamespace(rowcount=affected)

    @contextmanager
    def tx(*, write=False):
        try:
            yield Connection()
        except BaseException:
            events.append("rollback")
            raise
        else:
            events.append("commit")

    monkeypatch.setattr(repo, "_transaction", tx)
    monkeypatch.setattr(repo, "_live", lambda *a: record)
    monkeypatch.setattr(repo, "_read", lambda *a, **k: updated)
    if affected:
        assert repo.renew(record, actor=context.actor, valid_until=bound) == updated
        assert events == ["renew", "commit"]
    else:
        with pytest.raises(LocalRepositoryError):
            repo.renew(record, actor=context.actor, valid_until=bound)
        assert events == ["renew", "rollback"]
