"""Offline build core adversaries; injected fakes are never native evidence."""

from dataclasses import replace
from datetime import timedelta
import importlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from cardbi.local_validation.dashboard.dataset_contracts import scope_units
from cardbi.local_validation.dashboard.publication_contracts import build_input_binding
from tests.unit.local_validation.dashboard.test_dataset_publication import setup


def contracts():
    return importlib.import_module("cardbi.local_validation.dashboard.build_contracts")


def request():
    c = contracts()
    _, _, dataset, context, *_ = setup()
    return c.BuildRequest(dataset.scope), dataset, context


def test_request_digest_keeps_exact_source_job_receipts_separate_from_analysis():
    c = contracts()
    req, dataset, context = request()
    fixed = c.BuildRequest(dataset.scope, "source-job", context.receipts)
    assert fixed.digest(context.actor.actor_ref) != req.digest(context.actor.actor_ref)
    assert fixed.digest(context.actor.actor_ref) != c.BuildRequest(
        dataset.scope, "another-job", context.receipts
    ).digest(context.actor.actor_ref)
    with pytest.raises(Exception):
        c.BuildRequest(dataset.scope, "source-job", context.receipts[:-1])


def test_freeze_binds_exact_selection_without_a_candidate_header():
    c = contracts()
    req, dataset, context = request()
    frozen = c.FrozenBuild(
        context.build_id,
        context.actor.actor_ref,
        req.scope,
        req.digest(context.actor.actor_ref),
        context.receipts,
        dataset.manifest.dependencies,
        dataset.manifest.cutoff_utc,
        context.expected_generation,
        dataset.manifest.cutoff_utc,
        1,
    )
    assert frozen.snapshot_id and len(scope_units(req.scope)) == len(frozen.receipts)
    assert frozen.payload_sha256 == build_input_binding(
        build_id=context.build_id,
        actor_ref=context.actor.actor_ref,
        snapshot_id=frozen.snapshot_id,
        scope=req.scope,
        receipts=context.receipts,
        bucket_definitions=(),
        dependencies=dataset.manifest.dependencies,
        cutoff_utc=dataset.manifest.cutoff_utc,
    )
    assert replace(frozen, frozen_by_fence=2).payload_sha256 == frozen.payload_sha256
    with pytest.raises(Exception):
        replace(frozen, cutoff_utc=frozen.cutoff_utc - timedelta(seconds=1))


@pytest.mark.parametrize("field", ["receipts", "dependencies"])
def test_freeze_rejects_missing_or_conflicting_metadata(field):
    c = contracts()
    req, dataset, context = request()
    values = dict(
        build_id=context.build_id,
        actor_ref=context.actor.actor_ref,
        scope=req.scope,
        request_sha256=req.digest(context.actor.actor_ref),
        receipts=context.receipts,
        dependencies=dataset.manifest.dependencies,
        cutoff_utc=dataset.manifest.cutoff_utc,
        expected_generation=0,
        frozen_at_utc=dataset.manifest.cutoff_utc,
        frozen_by_fence=1,
    )
    values[field] = ()
    with pytest.raises(Exception):
        c.FrozenBuild(**values)


def test_core_modules_expose_separate_analysis_and_exact_job_entrypoints():
    service = importlib.import_module("cardbi.local_validation.dashboard.build_service")
    repository = importlib.import_module("cardbi.local_validation.dashboard.build_repository")
    assert service.DashboardBuildService and service.SourceJobBuilds and service.DashboardBuildPump
    assert repository.MySqlDashboardBuildRepository


def harness():
    c = contracts()
    service = importlib.import_module("cardbi.local_validation.dashboard.build_service")
    p, writer_module, dataset, context, storage, inputs, clock, _, _ = setup()
    records, freezes, requests = {}, {}, {}
    events = []

    class Store:
        def replay(self, req, actor, key):
            record = self.find(actor, key)
            if record is not None and requests[(actor.actor_ref, key)][1] != req.digest(
                actor.actor_ref
            ):
                raise ValueError("body conflict")
            return record

        def submit(self, req, actor, key):
            identity = (actor.actor_ref, key)
            if identity in requests:
                build_id, digest = requests[identity]
                if digest != req.digest(actor.actor_ref):
                    raise ValueError("body conflict")
                return records[build_id]
            build_id = f"build-{len(records)}"
            record = replace(
                storage.builds[context.build_id],
                build_id=build_id,
                actor_ref=actor.actor_ref,
                scope=req.scope,
                state="queued",
                owner=None,
                fence=0,
                lease_expires_at_utc=None,
                snapshot_id=None,
                payload_sha256=req.digest(actor.actor_ref),
                expected_generation=0,
            )
            records[build_id] = record
            requests[identity] = build_id, req.digest(actor.actor_ref)
            storage.builds[build_id] = record
            return record

        def find(self, actor, key):
            item = requests.get((actor.actor_ref, key))
            return None if item is None else self.get(item[0], actor)

        def get(self, build_id, actor):
            row = storage.builds[build_id]
            if row.actor_ref != actor.actor_ref:
                raise ValueError("own only")
            return row

        def claim(self, owner):
            row = next(
                (
                    r
                    for r in storage.builds.values()
                    if r.build_id in records and r.state == "queued"
                ),
                None,
            )
            if row is None:
                return None
            row = replace(
                row,
                state="running",
                owner=owner,
                fence=row.fence + 1,
                lease_expires_at_utc=clock.now + timedelta(minutes=10),
            )
            records[row.build_id] = storage.builds[row.build_id] = row
            return row

        def frozen(self, record):
            events.append("frozen-read")
            return freezes.get(record.build_id)

        def freeze(self, record, actor, held):
            events.append("freeze")
            held.attest(None)
            frozen = c.FrozenBuild(
                record.build_id,
                actor.actor_ref,
                record.scope,
                record.payload_sha256,
                tuple(sorted(held.receipts, key=lambda r: r.input_version_id)),
                held.bundle.manifest.dependencies,
                held.bundle.manifest.cutoff_utc,
                0,
                clock.now,
                record.fence,
            )
            freezes[record.build_id] = frozen
            storage.builds[record.build_id] = replace(record, payload_sha256=frozen.payload_sha256)
            return frozen

        def renew(self, record, *, actor, valid_until):
            current = self.get(record.build_id, actor)
            if (
                current.state != "running"
                or current.owner != record.owner
                or current.fence != record.fence
            ):
                from cardbi.local_validation.repository import _fail
                from cardbi.local_validation.contracts import LocalErrorCode

                _fail(LocalErrorCode.LEASE_LOST)
            current = replace(
                current,
                expires_at_utc=min(current.expires_at_utc, valid_until),
                lease_expires_at_utc=min(
                    clock.now + timedelta(seconds=60), current.expires_at_utc, valid_until
                ),
            )
            storage.builds[current.build_id] = current
            return current

        def fail(self, record, state):
            row = storage.builds[record.build_id]
            if row.state == "succeeded":
                return
            storage.builds[record.build_id] = replace(row, state=state.value)

        def publication(self, build_id, actor):
            row = self.get(build_id, actor)
            events.append("publication-readback")
            return storage.history.get(row.snapshot_id)

    store = Store()
    selected = SimpleNamespace(calls=0, receipts=context.receipts)

    def select(scope, actor):
        selected.calls += 1
        events.append("select")
        return selected.receipts

    class Authority:
        calls = 0
        broken = False

        @contextmanager
        def hold_exact(self, scope, receipts, actor, dependencies, *, lease=None):
            self.calls += 1
            events.append("hold")
            if self.broken:
                raise RuntimeError("retained proof absent")
            assert tuple(sorted(receipts, key=lambda r: r.input_version_id)) == tuple(
                sorted(context.receipts, key=lambda r: r.input_version_id)
            )
            if dependencies is not None:
                assert dependencies == inputs.bundle.manifest.dependencies
            if lease is not None:
                lease.limit(inputs.valid_until)
            yield SimpleNamespace(
                receipts=receipts,
                bundle=inputs.bundle,
                valid_until=inputs.valid_until,
                publication_inputs=inputs,
                attest=lambda connection: events.append("attest"),
                before_commit=lambda: events.append("precommit"),
            )

    authority = Authority()
    actor = SimpleNamespace(current=context.actor)

    def identity(previous):
        if previous.actor_ref != actor.current.actor_ref:
            raise ValueError("identity changed")
        return actor.current

    writers = service.PublishedDatasetWriters(
        storage, clock=lambda: clock.now, reauthorize=identity
    )

    api = service.DashboardBuildService(store, reauthorize=identity)
    pump = service.DashboardBuildPump(
        store,
        authority=authority,
        selection=SimpleNamespace(select=select),
        writers=writers,
        actors=lambda ref: actor.current,
        clock=lambda: clock.now,
    )
    return SimpleNamespace(
        c=c,
        service=service,
        store=store,
        storage=storage,
        api=api,
        pump=pump,
        selected=selected,
        authority=authority,
        actor=actor,
        context=context,
        dataset=dataset,
        events=events,
        clock=clock,
        freezes=freezes,
    )


def test_analysis_submit_poll_do_not_select_and_tick_uses_real_writer_readback():
    h = harness()
    status = h.api.submit(h.dataset.scope, h.context.actor, "key")
    assert h.selected.calls == h.authority.calls == 0
    assert h.api.get(status.build_id, h.context.actor) == status
    assert h.pump.tick("worker") is True
    assert h.selected.calls == 1
    result = h.api.get(status.build_id, h.context.actor)
    assert (
        result.state.value == "succeeded"
        and result.snapshot_id == h.freezes[status.build_id].snapshot_id
    )
    assert h.events.index("select") > h.events.index("frozen-read")
    assert "publication-readback" in h.events
    assert h.api.submit(h.dataset.scope, h.context.actor, "key").build_id == status.build_id
    assert h.selected.calls == 1


def test_recovery_after_freeze_never_calls_latest_selection():
    h = harness()
    row = h.store.submit(h.c.BuildRequest(h.dataset.scope), h.context.actor, "key")
    claimed = h.store.claim("first")
    with h.authority.hold_exact(h.dataset.scope, h.context.receipts, h.context.actor, None) as held:
        h.store.freeze(claimed, h.context.actor, held)
    h.storage.builds[row.build_id] = replace(
        h.storage.builds[row.build_id], state="queued", owner=None
    )
    h.selected.receipts = ()
    assert h.pump.tick("recovery")
    assert h.selected.calls == 0
    assert h.api.get(row.build_id, h.context.actor).state.value == "succeeded"


def test_missing_frozen_native_evidence_fails_without_reselection():
    h = harness()
    row = h.store.submit(h.c.BuildRequest(h.dataset.scope), h.context.actor, "key")
    claimed = h.store.claim("first")
    with h.authority.hold_exact(h.dataset.scope, h.context.receipts, h.context.actor, None) as held:
        h.store.freeze(claimed, h.context.actor, held)
    h.storage.builds[row.build_id] = replace(
        h.storage.builds[row.build_id], state="queued", owner=None
    )
    h.authority.broken = True
    assert h.pump.tick("recovery")
    assert h.selected.calls == 0 and not h.storage.history


def test_authorization_precedes_initial_selection_and_hold():
    h = harness()
    h.api.submit(h.dataset.scope, h.context.actor, "key")
    h.actor.current = replace(
        h.context.actor, institution_ids=(h.context.actor.institution_ids[0],)
    )
    assert h.pump.tick("worker")
    assert h.selected.calls == h.authority.calls == 0


def test_explicit_analysis_31_day_scope_and_own_poll():
    from cardbi.contracts.report_input import DateWindow
    from datetime import date

    h = harness()
    scope = replace(h.dataset.scope, window=DateWindow(date(2026, 10, 1), date(2026, 10, 31)))
    status = h.api.submit(scope, h.context.actor, "wide")
    assert len(scope_units(status.scope)) == 62
    with pytest.raises(Exception):
        h.api.get(status.build_id, replace(h.context.actor, actor_ref="other"))
    with pytest.raises(Exception):
        h.api.submit(
            replace(scope, window=DateWindow(date(2026, 10, 1), date(2026, 11, 1))),
            h.context.actor,
            "invalid",
        )


def test_same_key_conflicts_after_payload_phase_change():
    h = harness()
    h.api.submit(h.dataset.scope, h.context.actor, "key")
    h.pump.tick("worker")
    with pytest.raises(ValueError, match="body conflict"):
        h.api.submit(
            replace(h.dataset.scope, institution_ids=(h.dataset.scope.institution_ids[0],)),
            h.context.actor,
            "key",
        )
    assert h.selected.calls == 1


def test_prior_pointer_cas_conflict_preserves_winner_and_inputs():
    from cardbi.local_validation.dashboard.publication_contracts import scope_digest

    h = harness()
    before = h.context.receipts
    h.storage.pointers[(h.context.actor.actor_ref, scope_digest(h.dataset.scope))] = 9
    status = h.api.submit(h.dataset.scope, h.context.actor, "key")
    assert h.pump.tick("worker")
    assert h.api.get(status.build_id, h.context.actor).state.value == "failed"
    assert list(h.storage.pointers.values()) == [9] and not h.storage.history
    assert h.context.receipts == before


def test_forged_typed_receipt_without_real_history_never_completes():
    from cardbi.local_validation.dashboard.publication_contracts import (
        make_receipt,
        StoredDataset,
        DatasetHeader,
    )

    h = harness()

    def fake_writer(context, inputs, *, lease):
        def publish(dataset, expected_revision):
            return make_receipt(
                context,
                StoredDataset(
                    DatasetHeader(
                        dataset.snapshot_id,
                        context.actor.actor_ref,
                        dataset.scope,
                        dataset.dataset_sha256,
                        h.clock.now,
                        context.expires_at_utc,
                        len(dataset.evidence),
                        len(dataset.members),
                        len(dataset.cells),
                    ),
                    dataset,
                    tuple(sorted((r.input_version_id, r.receipt_id) for r in context.receipts)),
                ),
                h.clock.now,
            )

        return SimpleNamespace(publish=publish)

    h.pump._writers = fake_writer
    status = h.api.submit(h.dataset.scope, h.context.actor, "key")
    h.pump.tick("worker")
    assert h.api.get(status.build_id, h.context.actor).state.value == "unknown"
    assert not h.storage.history


def test_source_job_adapter_never_selects_latest_and_replays_without_reopening():
    from cardbi.local_validation.contracts import LocalJobState

    h = harness()

    class Job:
        def __post_init__(self):
            pass

    job = Job()
    job.job_id = "source-job"
    job.actor_ref = h.context.actor.actor_ref
    job.state = LocalJobState.SUCCEEDED
    job.cancel_requested = False
    job.snapshot_id = "f" * 64
    job.publication_receipt_id = "source-original"
    job.request = SimpleNamespace(
        window=h.dataset.scope.window,
        comparison_window=None,
        institution_ids=h.dataset.scope.institution_ids,
        launch_keys=tuple(r.reuse_key.launch_key for r in h.context.receipts),
    )
    job.units = tuple(
        SimpleNamespace(input_receipt=r, reuse_key=r.reuse_key) for r in h.context.receipts
    )

    def submit_fixed(req, actor, key, held):
        row = h.store.submit(req, actor, key)
        row = replace(row, fence=1)
        h.storage.builds[row.build_id] = row
        h.store.freeze(row, actor, held)
        return h.storage.builds[row.build_id]

    h.store.submit_fixed = submit_fixed
    adapter = h.service.SourceJobBuilds(
        h.store,
        jobs=SimpleNamespace(inspect_job=lambda *args: job),
        authority=h.authority,
        reauthorize=lambda actor: actor,
    )
    row = adapter.submit(
        h.dataset.scope, h.context.receipts, h.context.actor, "source-job", "job-key"
    )
    assert row.build_id in h.freezes and h.selected.calls == 0
    calls = h.authority.calls
    h.authority.broken = True
    assert (
        adapter.submit(
            h.dataset.scope, h.context.receipts, h.context.actor, "source-job", "job-key"
        )
        == row
    )
    assert h.authority.calls == calls and h.selected.calls == 0
    with pytest.raises(ValueError, match="body conflict"):
        adapter.submit(
            h.dataset.scope, h.context.receipts, h.context.actor, "different-job", "job-key"
        )


def test_job_scope_receipts_mismatch_rejected_before_native_hold():
    h = harness()
    job = SimpleNamespace(
        __post_init__=lambda: None,
        job_id="job",
        actor_ref=h.context.actor.actor_ref,
        state=None,
        cancel_requested=False,
        snapshot_id=None,
        publication_receipt_id=None,
        request=SimpleNamespace(
            window=h.dataset.scope.window,
            comparison_window=None,
            institution_ids=h.dataset.scope.institution_ids,
        ),
        units=(),
    )
    adapter = h.service.SourceJobBuilds(
        h.store,
        jobs=SimpleNamespace(inspect_job=lambda *a: job),
        authority=h.authority,
        reauthorize=lambda a: a,
    )
    with pytest.raises(Exception):
        adapter.submit(h.dataset.scope, h.context.receipts, h.context.actor, "job", "key")
    assert h.authority.calls == h.selected.calls == 0


@pytest.mark.parametrize("state", ["queued", "running", "failed", "unknown", "expired"])
def test_public_status_redacts_all_staged_snapshots_and_has_closed_version(state):
    c = contracts()
    _, _, _, context, storage, *_ = setup()
    record = replace(storage.builds[context.build_id], state=state, snapshot_id="f" * 64)
    status = c.BuildStatus.of(record)
    assert status.snapshot_id is None
    assert status.version == "cardbi.dashboard-build-status.v1"
    assert set(status.__dataclass_fields__) == {
        "build_id",
        "state",
        "scope",
        "expires_at_utc",
        "snapshot_id",
        "version",
    }


@pytest.mark.parametrize(
    "mutation", ["id", "scope", "utc", "state", "hash", "missing_success", "staged"]
)
def test_public_status_is_validated_not_a_mutable_build_authority(mutation):
    c = contracts()
    _, dataset, context = request()
    values = dict(
        build_id="build",
        state=c.BuildState.SUCCEEDED,
        scope=dataset.scope,
        expires_at_utc=context.expires_at_utc,
        snapshot_id="a" * 64,
    )
    changes = {
        "id": dict(build_id="x" * 65),
        "scope": dict(scope=None),
        "utc": dict(expires_at_utc=context.expires_at_utc.replace(tzinfo=None)),
        "state": dict(state="succeeded"),
        "hash": dict(snapshot_id="not-a-digest"),
        "missing_success": dict(snapshot_id=None),
        "staged": dict(state=c.BuildState.RUNNING),
    }
    with pytest.raises(Exception):
        c.BuildStatus(**(values | changes[mutation]))


def test_succeeded_record_without_snapshot_is_not_a_public_success():
    c = contracts()
    _, _, _, context, storage, *_ = setup()
    with pytest.raises(Exception):
        c.BuildStatus.of(
            replace(storage.builds[context.build_id], state="succeeded", snapshot_id=None)
        )


def test_confirmed_absent_freeze_defers_without_failure_or_blind_dml():
    h = harness()
    status = h.api.submit(h.dataset.scope, h.context.actor, "key")
    count = 0

    def absent(*args):
        nonlocal count
        count += 1
        raise h.c.FreezeNotCommitted()

    h.store.freeze = absent
    assert h.pump.tick("worker")
    assert count == 1 and not h.freezes and not h.storage.history
    assert h.api.get(status.build_id, h.context.actor).state.value == "running"


def test_verified_zero_31_days_62_exact_units_freeze_without_source_budget_change():
    from datetime import date
    from cardbi.contracts.report_input import DateWindow
    from tests.unit.local_validation.test_report_builder import fixture
    from tests.unit.local_validation.dashboard.test_dataset import build

    c = contracts()
    _, _, context = request()
    scope = replace(context.actor, institution_ids=context.actor.institution_ids)
    from cardbi.local_validation.dashboard.contracts import DashboardScope

    chosen = DashboardScope(
        DateWindow(date(2026, 10, 1), date(2026, 10, 31)), None, scope.institution_ids
    )
    bundle, receipts = fixture(days=tuple(range(1, 32)), empty=True)
    dataset = build(bundle, chosen)
    frozen = c.FrozenBuild(
        "wide",
        context.actor.actor_ref,
        chosen,
        c.BuildRequest(chosen).digest(context.actor.actor_ref),
        receipts,
        dataset.manifest.dependencies,
        dataset.manifest.cutoff_utc,
        0,
        dataset.manifest.cutoff_utc,
        1,
    )
    assert len(frozen.receipts) == 62 and all(r.accepted_count == 0 for r in receipts)
    from cardbi.local_validation.contracts import LocalPolicy

    assert (LocalPolicy().max_days, LocalPolicy().max_units) == (7, 14)


def test_mixed_source_binding_is_rejected_before_a_freeze():
    c = contracts()
    _, dataset, context = request()
    first = context.receipts[0]
    bad = (
        replace(first, reuse_key=replace(first.reuse_key, binding_generation="drift")),
        *context.receipts[1:],
    )
    with pytest.raises(Exception):
        c.FrozenBuild(
            "bad",
            context.actor.actor_ref,
            dataset.scope,
            c.BuildRequest(dataset.scope).digest(context.actor.actor_ref),
            bad,
            dataset.manifest.dependencies,
            dataset.manifest.cutoff_utc,
            0,
            dataset.manifest.cutoff_utc,
            1,
        )


def test_revocation_during_hold_is_rechecked_before_freeze():
    h = harness()
    original = h.authority.hold_exact

    @contextmanager
    def revoked(*args, **kwargs):
        with original(*args, **kwargs) as held:
            h.actor.current = replace(
                h.context.actor, institution_ids=(h.context.actor.institution_ids[0],)
            )
            yield held

    h.authority.hold_exact = revoked
    h.api.submit(h.dataset.scope, h.context.actor, "key")
    assert h.pump.tick("worker")
    assert not h.freezes and not h.storage.history


def test_lost_publication_ack_resolves_original_receipt_without_second_publish():
    from cardbi.local_validation.dashboard.publication_contracts import CommitUnknown

    h = harness()
    original = h.pump._writers
    calls = []

    def lost(context, inputs, *, lease):
        writer = original(context, inputs, lease=lease)

        def publish(dataset, generation):
            calls.append("publish")
            writer.publish(dataset, generation)
            raise CommitUnknown()

        return SimpleNamespace(publish=publish)

    h.pump._writers = lost
    status = h.api.submit(h.dataset.scope, h.context.actor, "key")
    assert h.pump.tick("worker")
    assert h.api.get(status.build_id, h.context.actor).state.value == "succeeded"
    assert calls == ["publish"] and h.selected.calls == 1
    receipt = h.store.publication(status.build_id, h.context.actor)
    for key in h.storage.pointers:
        h.storage.pointers[key] += 1
    assert h.store.publication(status.build_id, h.context.actor) == receipt
    assert h.pump.tick("other") is False
