"""Synthetic protocol adversaries; no DB, source artifacts or credentials."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta, date
import importlib
from types import SimpleNamespace

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from tests.helpers.local_validation import principal, AUB
from tests.unit.local_validation.dashboard.test_dataset import build
from tests.unit.local_validation.test_report_builder import fixture, GENERATED


def modules():
    return (
        importlib.import_module("cardbi.local_validation.dashboard.publication_contracts"),
        importlib.import_module("cardbi.local_validation.dashboard.dataset_repository"),
    )


class MemoryStore:
    """Rollback-aware storage double; pure production validation is still real."""

    def __init__(self, contracts, context, dataset):
        self.c = contracts
        self.builds = {
            context.build_id: contracts.BuildRecord(
                context.build_id,
                context.actor.actor_ref,
                dataset.scope,
                contracts.build_binding(context, dataset),
                context.expected_generation,
                context.owner,
                context.fence,
                GENERATED + timedelta(hours=1),
                GENERATED + timedelta(hours=2),
                "running",
                None,
            )
        }
        self.headers, self.datasets, self.history, self.pointers = {}, {}, {}, {}
        self.native = None
        self.cell_reads = 0
        self.fail_stage = False
        self.unknown = None
        self.before_write = None

    @contextmanager
    def transaction(self, *, write=False):
        if write and self.before_write:
            callback, self.before_write = self.before_write, None
            callback()
        before = deepcopy((self.builds, self.headers, self.datasets, self.history, self.pointers))
        try:
            yield self
        except BaseException:
            if write:
                self.builds, self.headers, self.datasets, self.history, self.pointers = before
            raise
        if write and self.unknown:
            mode, self.unknown = self.unknown, None
            if mode == "rollback":
                self.builds, self.headers, self.datasets, self.history, self.pointers = before
            raise self.c.CommitUnknown()

    def build(self, identity, *, lock=False):
        return self.builds.get(identity)

    def header(self, identity):
        return self.headers.get(identity)

    def dataset(self, header):
        self.cell_reads += 1
        return self.datasets[header.snapshot_id]

    def publication(self, identity):
        return self.history.get(identity)

    def stage(self, state, context, encoded=None):
        if self.fail_stage:
            raise RuntimeError("synthetic staging failure")
        self.headers[state.header.snapshot_id] = state.header
        self.datasets[state.header.snapshot_id] = state
        self.builds[context.build_id] = replace(
            self.builds[context.build_id], snapshot_id=state.header.snapshot_id
        )

    def verify_staged(self, header, inputs):
        if (
            self.headers.get(header.snapshot_id) != header
            or self.datasets[header.snapshot_id].header != header
        ):
            raise SnapshotContractError("INPUT_MISMATCH")
        expected = tuple(sorted((r["input_version_id"], r["receipt_id"]) for r in inputs))
        if self.datasets[header.snapshot_id].receipt_ids != expected:
            raise SnapshotContractError("MEMBER_MISMATCH")

    def finish(self, context, receipt):
        key = (receipt.actor_ref, receipt.scope_sha256)
        current = self.pointers.get(key, 0)
        if current != receipt.expected_generation:
            raise SnapshotContractError("PUBLICATION_CONFLICT")
        self.history[receipt.snapshot_id] = receipt
        self.pointers[key] = receipt.generation
        self.builds[context.build_id] = replace(self.builds[context.build_id], state="succeeded")


class Inputs:
    def __init__(self, bundle):
        self.bundle, self.calls, self.active, self.valid = bundle, 0, False, True
        self.valid_until = GENERATED + timedelta(days=30)

    @contextmanager
    def hold(self, context, dataset):
        self.calls += 1
        self.active = True
        try:
            yield self
        finally:
            self.active = False

    def attest(self, connection):
        assert self.active
        if not self.valid:
            raise SnapshotContractError("MEMBER_MISMATCH")
        return self.bundle

    def before_commit(self):
        if not self.valid:
            raise SnapshotContractError("MEMBER_MISMATCH")


def setup():
    c, repo = modules()
    bundle, receipts = fixture()
    dataset = build(bundle)
    context = c.DashboardWriteContext(
        "synthetic-build",
        principal(),
        "synthetic-owner",
        1,
        0,
        receipts,
        GENERATED + timedelta(days=1),
    )
    store, inputs = MemoryStore(c, context, dataset), Inputs(bundle)
    clock = SimpleNamespace(now=GENERATED)

    def identity(actor):
        return actor

    writer = repo.DashboardDatasetWriter(
        store, inputs=inputs, context=lambda: context, clock=lambda: clock.now, reauthorize=identity
    )
    reader = repo.DashboardDatasetReader(store, clock=lambda: clock.now, reauthorize=identity)
    return c, repo, dataset, context, store, inputs, clock, writer, reader


def test_authorized_publication_and_exact_replay_have_historical_proof():
    c, _, dataset, context, store, inputs, _, writer, reader = setup()
    receipt = writer.publish(dataset, 0)
    assert receipt.generation == 1 and receipt.member_count == 8
    assert store.builds[context.build_id].state == "succeeded"
    assert not inputs.active
    assert writer.publish(dataset, 0) == receipt
    store.pointers[(receipt.actor_ref, receipt.scope_sha256)] = 2
    with reader.hold(dataset.snapshot_id, principal()) as held:
        assert held == dataset
    assert inputs.calls == 1


@pytest.mark.parametrize("phase", ["stage", "cas", "unknown_rollback"])
def test_failure_keeps_prior_pointer_and_no_publication_history(phase):
    c, _, dataset, context, store, _, _, writer, _ = setup()
    key = (context.actor.actor_ref, c.scope_digest(dataset.scope))
    store.pointers[key] = 9
    if phase == "stage":
        store.fail_stage = True
    elif phase == "unknown_rollback":
        store.unknown = "rollback"
    with pytest.raises((RuntimeError, SnapshotContractError)):
        writer.publish(dataset, 0)
    assert store.pointers[key] == 9 and store.history == {}


def test_resealed_forged_money_is_not_source_authority():
    _, _, dataset, _, store, inputs, _, writer, _ = setup()
    from cardbi.local_validation.dashboard.dataset_contracts import dataset_digest

    object.__setattr__(dataset.cells[0], "attempt_amount", dataset.cells[0].attempt_amount + 1)
    object.__setattr__(dataset, "dataset_sha256", dataset_digest(dataset))
    with pytest.raises(SnapshotContractError):
        writer.publish(dataset, 0)
    assert inputs.calls == 1 and not store.headers and not store.history


def test_unauthorized_actor_scope_rejects_before_inputs_or_cells():
    _, repo, dataset, context, store, inputs, clock, _, _ = setup()
    actor = replace(context.actor, institution_ids=(AUB,))
    writer = repo.DashboardDatasetWriter(
        store,
        inputs=inputs,
        context=lambda: replace(context, actor=actor),
        clock=lambda: clock.now,
        reauthorize=lambda a: a,
    )
    with pytest.raises(SnapshotContractError):
        writer.publish(dataset, 0)
    assert inputs.calls == 0 and store.cell_reads == 0


@pytest.mark.parametrize("change", ["owner", "fence", "cancel", "expiry", "source"])
def test_live_gate_rechecks_owner_fence_cancel_expiry_and_source(change):
    _, _, dataset, context, store, inputs, clock, writer, _ = setup()
    original_stage = store.stage

    def stage(state, current, encoded=None):
        original_stage(state, current, encoded)

        def mutate():
            row = store.builds[context.build_id]
            if change == "owner":
                row = replace(row, owner="different-owner")
            elif change == "fence":
                row = replace(row, fence=2)
            elif change == "cancel":
                row = replace(row, state="failed")
            elif change == "expiry":
                clock.now += timedelta(hours=3)
            else:
                inputs.valid = False
            store.builds[context.build_id] = row

        store.before_write = mutate

    store.stage = stage
    with pytest.raises(SnapshotContractError):
        writer.publish(dataset, 0)
    assert store.history == {} and store.pointers == {}


def test_unknown_success_recovers_original_receipt_without_reinsert():
    _, _, dataset, _, store, _, _, writer, _ = setup()
    original = store.finish

    def finish(context, receipt):
        original(context, receipt)
        store.unknown = "commit"

    store.finish = finish
    receipt = writer.publish(dataset, 0)
    assert receipt == store.history[dataset.snapshot_id]
    assert writer.publish(dataset, 0) == receipt


def test_staged_header_receipt_is_not_publication_authority():
    _, _, dataset, _, store, _, _, writer, reader = setup()
    store.finish = lambda *args: (_ for _ in ()).throw(
        SnapshotContractError("PUBLICATION_CONFLICT")
    )
    with pytest.raises(SnapshotContractError):
        writer.publish(dataset, 0)
    with pytest.raises(SnapshotContractError):
        with reader.hold(dataset.snapshot_id, principal()):
            pytest.fail("staging is not publication")


def test_reader_expiry_and_consumer_exception_preservation():
    _, _, dataset, _, store, _, clock, writer, reader = setup()
    writer.publish(dataset, 0)
    with pytest.raises(SnapshotContractError):
        with reader.hold(dataset.snapshot_id, principal()):
            clock.now += timedelta(days=2)
    clock.now = GENERATED
    with pytest.raises(RuntimeError, match="consumer wins"):
        with reader.hold(dataset.snapshot_id, principal()):
            store.history.clear()
            raise RuntimeError("consumer wins")


def test_reader_authorizes_before_cells_and_rejects_tampered_history():
    _, _, dataset, _, store, _, _, writer, reader = setup()
    receipt = writer.publish(dataset, 0)
    before = store.cell_reads
    with pytest.raises(SnapshotContractError):
        with reader.hold(dataset.snapshot_id, replace(principal(), institution_ids=(AUB,))):
            pass
    assert store.cell_reads == before
    object.__setattr__(receipt, "generation", 99)
    with pytest.raises(SnapshotContractError):
        with reader.hold(dataset.snapshot_id, principal()):
            pass


def test_relational_roundtrip_and_no_unknown_core_columns():
    _, _, dataset, _, store, _, _, writer, _ = setup()
    mapping = importlib.import_module("cardbi.local_validation.dashboard.dataset_mapping")
    writer.publish(dataset, 0)
    state = store.datasets[dataset.snapshot_id]
    rows = mapping.encode(state)
    assert mapping.decode(rows) == state
    rows["cell"][0]["masked_card_group"] = "forbidden"
    with pytest.raises(SnapshotContractError):
        mapping.decode(rows)


@pytest.mark.parametrize("change", [None, "missing", "extra", "different", "overflow"])
def test_staged_gate_bounds_input_metadata_and_never_loads_population(change):
    from cardbi.local_validation.dashboard.dataset_mapping import encode
    from cardbi.local_validation.dashboard.dataset_transactions import SqlDatasetTransaction

    _, _, dataset, _, store, _, _, writer, _ = setup()
    writer.publish(dataset, 0)
    state = store.datasets[dataset.snapshot_id]
    encoded = encode(state)
    inputs = encoded["input"]
    observed = inputs
    if change == "missing":
        observed = inputs[1:]
    elif change == "extra":
        observed = inputs + (dict(inputs[0], input_version_id="0" * 64),)
    elif change == "different":
        observed = (dict(inputs[0], receipt_id="changed"),) + inputs[1:]
    elif change == "overflow":
        observed = tuple(dict(inputs[0], input_version_id=f"{i:064x}") for i in range(100))
    calls = []

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def mappings(self):
            return self

        def all(self):
            return self.rows

    class Connection:
        def execute(self, query):
            table = query.get_final_froms()[0].name
            limit = None if query._limit_clause is None else query._limit_clause.value
            calls.append((table, limit))
            assert table in {"local_dashboard_dataset", "local_dashboard_input"}
            if table == "local_dashboard_input":
                assert limit is not None and 0 < limit <= 63
                return Result(observed[:limit])
            return Result(encoded["dataset"])

    tx = SqlDatasetTransaction(Connection())
    if change is None:
        tx.verify_staged(state.header, inputs)
    else:
        with pytest.raises(SnapshotContractError):
            tx.verify_staged(state.header, inputs)
    assert calls == [("local_dashboard_dataset", 2), ("local_dashboard_input", 63)]


def test_input_retention_unknown_domain_is_conservative_and_no_deletes():
    retention = importlib.import_module("cardbi.local_validation.dashboard.retention")

    class Missing:
        def execute(self, statement):
            raise RuntimeError("table not deployed")

    assert retention.dashboard_input_dependencies(Missing(), "a" * 64) is None


@pytest.mark.parametrize("days", [(17, 18), tuple(range(1, 32))])
def test_trusted_input_adapter_keeps_all_native_holds_through_gate_and_closes_them(
    monkeypatch, days
):
    holds = importlib.import_module("cardbi.local_validation.dashboard.input_holds")
    _, _, dataset, context, _, _, _, _, _ = setup()
    events = []
    from cardbi.contracts.report_input import DateWindow
    from cardbi.local_validation.dashboard.contracts import DashboardScope

    bundle, receipts = fixture(days=days, empty=len(days) > 2)
    context = replace(context, receipts=receipts)
    dataset = build(
        bundle,
        DashboardScope(
            DateWindow(date(2026, 10, min(days)), date(2026, 10, max(days))),
            None,
            context.actor.institution_ids,
        ),
    )

    @contextmanager
    def authenticated(attempt):
        events.append("enter")
        receipt = next(r for r in receipts if r.attempt_id == attempt)
        candidate = SimpleNamespace(
            evidence=SimpleNamespace(
                finished_at_utc=GENERATED,
                reuse_key=receipt.reuse_key,
                attempt_id=receipt.attempt_id,
            )
        )
        pin = SimpleNamespace(
            candidate=candidate, assert_identity=lambda: events.append("identity")
        )
        try:
            yield pin
        finally:
            events.append("exit")

    class Engine:
        @contextmanager
        def connect(self):
            yield SimpleNamespace()

    authority = SimpleNamespace(hold_pinned=authenticated)
    repo = SimpleNamespace(
        _engine=Engine(),
        _clock=lambda: GENERATED,
        _ledger=SimpleNamespace(_attempt=lambda conn, identity: identity),
        _authority=authority,
        _current=lambda key: next(r.reuse_key for r in receipts if r.reuse_key.launch_key == key),
    )
    repo._read_one = lambda conn, receipt, actual: [
        r for r in bundle.rows if r.selection.input_version_id == receipt.input_version_id
    ]
    monkeypatch.setattr(holds, "_assemble_bundle", lambda receipts, rows: bundle)
    monkeypatch.setattr(holds, "attest_metadata", lambda *args: events.append("metadata"))
    monkeypatch.setattr(holds, "qualify_membership_shape", lambda conn: None)
    monkeypatch.setattr(holds, "_check_candidate", lambda *args: None)
    provider = holds.DashboardInputHoldProvider(repo, pinned_authority=authority)
    with provider.hold(context, dataset) as held:
        assert events.count("exit") == 0
        assert held.attest(SimpleNamespace()) == bundle
        assert events.count("exit") == 0 and events.count("enter") == len(receipts)
    assert events.count("exit") == len(receipts)
    with pytest.raises(SnapshotContractError):
        held.attest(SimpleNamespace())


def test_reader_rejects_a_header_not_matching_held_state_even_with_original_receipt():
    _, _, dataset, _, store, _, _, writer, reader = setup()
    writer.publish(dataset, 0)
    store.headers[dataset.snapshot_id] = replace(store.headers[dataset.snapshot_id], cell_count=999)
    with pytest.raises(SnapshotContractError):
        with reader.hold(dataset.snapshot_id, principal()):
            pass


def test_cas_requires_build_already_bound_to_staged_snapshot():
    _, _, dataset, context, store, _, _, writer, _ = setup()
    original = store.stage

    def stage(state, current, encoded=None):
        original(state, current, encoded)
        store.builds[context.build_id] = replace(store.builds[context.build_id], snapshot_id=None)

    store.stage = stage
    with pytest.raises(SnapshotContractError):
        writer.publish(dataset, 0)
    assert store.history == {} and store.pointers == {}


def test_lease_cannot_expire_during_expensive_source_attestation():
    _, _, dataset, _, store, inputs, clock, writer, _ = setup()
    original = inputs.attest
    count = 0

    def attest(connection):
        nonlocal count
        result = original(connection)
        count += 1
        if count == 2:
            clock.now += timedelta(hours=3)
        return result

    inputs.attest = attest
    with pytest.raises(SnapshotContractError):
        writer.publish(dataset, 0)
    assert store.history == {}


@pytest.mark.parametrize("changed", [0, 1])
def test_sql_adapter_keeps_history_pointer_and_build_in_one_transaction(changed):
    sql = importlib.import_module("cardbi.local_validation.dashboard.dataset_transactions")
    from sqlalchemy.dialects.mysql import dialect as mysql_dialect

    _, _, dataset, context, memory, _, _, writer, _ = setup()
    receipt = writer.publish(dataset, 0)
    statements, effects = [], []

    class Connection:
        dialect = mysql_dialect()

        @contextmanager
        def connect(self):
            yield self

        def begin(self):
            return SimpleNamespace(
                commit=lambda: effects.append("commit"), rollback=lambda: effects.append("rollback")
            )

        def execute(self, statement, parameters=None):
            statements.append(str(statement.compile(dialect=self.dialect)))
            if statement.is_select:
                return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: None))
            return SimpleNamespace(rowcount=changed)

    connection = Connection()
    store = sql.MySqlDashboardStore(connection)
    if changed:
        with store.transaction(write=True) as tx:
            tx.finish(context, receipt)
        assert effects == ["commit"]
    else:
        with pytest.raises(SnapshotContractError):
            with store.transaction(write=True) as tx:
                tx.finish(context, receipt)
        assert effects == ["rollback"]
    assert [s.split()[0] for s in statements] == ["SELECT", "INSERT", "INSERT", "UPDATE"]
    assert "local_dashboard_publication" in statements[1]
    assert "local_dashboard_pointer" in statements[2]
    assert "local_dashboard_build" in statements[3] and "lease_generation" in statements[3]


def test_receipt_codec_rejects_unapproved_columns():
    _, _, dataset, _, _, _, _, writer, _ = setup()
    mapping = importlib.import_module("cardbi.local_validation.dashboard.dataset_mapping")
    receipt = writer.publish(dataset, 0)
    row = mapping.receipt_values(receipt)
    assert mapping.decode_receipt(row) == receipt
    row["arbitrary_authority"] = True
    with pytest.raises(SnapshotContractError):
        mapping.decode_receipt(row)


def test_identity_revocation_is_checked_at_hold_exit_without_source_reads():
    _, repo, dataset, _, store, inputs, clock, writer, _ = setup()
    writer.publish(dataset, 0)
    actor = principal()

    def reauthorize(previous):
        return actor

    reader = repo.DashboardDatasetReader(store, clock=lambda: clock.now, reauthorize=reauthorize)
    before = inputs.calls
    with pytest.raises(SnapshotContractError):
        with reader.hold(dataset.snapshot_id, actor):
            actor = replace(actor, institution_ids=(AUB,))
    assert inputs.calls == before


def test_native_proof_finalization_failure_before_commit_rolls_back_entire_cas():
    _, _, dataset, _, store, inputs, _, writer, _ = setup()
    original = store.finish

    def finish(context, receipt):
        original(context, receipt)
        inputs.valid = False

    store.finish = finish
    with pytest.raises(SnapshotContractError):
        writer.publish(dataset, 0)
    assert store.history == {} and store.pointers == {}


def test_postcommit_hold_exit_failure_resolves_only_original_durable_receipt():
    _, _, dataset, _, store, inputs, _, writer, _ = setup()
    original = inputs.hold

    @contextmanager
    def hold(context, candidate):
        with original(context, candidate) as proof:
            yield proof
        raise SnapshotContractError("INVALID_TIME")

    inputs.hold = hold
    receipt = writer.publish(dataset, 0)
    assert receipt == store.history[dataset.snapshot_id] and inputs.calls == 1


@pytest.mark.parametrize(
    "relation,field,value",
    [
        ("dataset", "dataset_sha256", "0" * 64),
        ("input", "member_sha256", "0" * 64),
        ("member", "canonical_digest", "0" * 64),
        ("cell", "success_count", 999),
        ("dependency", "version", "forged-version"),
    ],
)
def test_reader_relational_codec_rejects_tampered_bound_rows(relation, field, value):
    _, _, dataset, _, store, _, _, writer, _ = setup()
    mapping = importlib.import_module("cardbi.local_validation.dashboard.dataset_mapping")
    writer.publish(dataset, 0)
    rows = mapping.encode(store.datasets[dataset.snapshot_id])
    rows[relation][0][field] = value
    with pytest.raises(SnapshotContractError):
        mapping.decode(rows)


@pytest.mark.parametrize("phase", ["entry", "exit"])
@pytest.mark.parametrize("change", ["expiry", "identity"])
def test_reader_rechecks_clock_and_identity_after_full_load(phase, change):
    _, repo, dataset, _, store, _, clock, writer, _ = setup()
    writer.publish(dataset, 0)
    current_actor = principal()
    reader = repo.DashboardDatasetReader(
        store, clock=lambda: clock.now, reauthorize=lambda a: current_actor
    )
    original = store.dataset
    calls = 0

    def load(header):
        nonlocal calls, current_actor
        state = original(header)
        calls += 1
        if calls == (1 if phase == "entry" else 2):
            if change == "expiry":
                clock.now = header.expires_at_utc + timedelta(seconds=1)
            else:
                current_actor = replace(principal(), institution_ids=(AUB,))
        return state

    store.dataset = load
    with pytest.raises(SnapshotContractError):
        with reader.hold(dataset.snapshot_id, principal()):
            if phase == "entry":
                pytest.fail("entry yielded after expiry/revocation during aggregate load")


def test_reader_final_exit_time_check_follows_population_comparison(monkeypatch):
    c, _, dataset, _, _, _, clock, writer, reader = setup()
    writer.publish(dataset, 0)
    original = c.StoredDataset.__eq__

    def equal(left, right):
        result = original(left, right)
        clock.now = left.header.expires_at_utc + timedelta(seconds=1)
        return result

    monkeypatch.setattr(c.StoredDataset, "__eq__", equal)
    with pytest.raises(SnapshotContractError):
        with reader.hold(dataset.snapshot_id, principal()):
            pass
