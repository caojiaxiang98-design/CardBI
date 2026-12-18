"""Archive protocol adversaries on synthetic held publication, no SQL/source."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import importlib
import importlib.util
from types import SimpleNamespace

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.report_artifacts import LocalReportArtifactMetadata
from tests.helpers.local_validation import principal, AUB
from tests.unit.local_validation.dashboard.test_dataset_publication import (
    setup as publication_setup,
)


def modules():
    assert importlib.util.find_spec("cardbi.local_validation.dashboard.archive"), (
        "archive service missing"
    )
    return tuple(
        importlib.import_module("cardbi.local_validation.dashboard." + name)
        for name in ("archive", "archive_repository", "archive_authority", "archive_artifacts")
    )


class Rows:
    """Rollback-aware DML boundary only; production repository/service remain real."""

    def __init__(self):
        self.records, self.events = {}, {}
        self.unknown = None
        self.fail_audit = False
        self.before_finish = None
        self.native = None
        self.writes = 0

    @contextmanager
    def transaction(self, *, write=False):
        before = deepcopy((self.records, self.events))
        try:
            yield self
        except BaseException:
            if write:
                self.records, self.events = before
            raise
        if write:
            self.writes += 1
            if self.unknown:
                mode, self.unknown = self.unknown, None
                if mode == "rollback":
                    self.records, self.events = before
                from cardbi.local_validation.dashboard.archive_contracts import ArchiveCommitUnknown

                raise ArchiveCommitUnknown()

    def load(self, identity, actor_ref=None, *, lock=False):
        row = self.records.get(identity)
        return row if row and actor_ref in (None, row.actor_ref) else None

    def insert(self, row, encoded):
        if row.archive_id in self.records:
            raise SnapshotContractError("DUPLICATE_INPUT")
        self.records[row.archive_id] = row

    def save(self, row, claim):
        old = self.records[row.archive_id]
        if old.owner != claim.owner or old.fence != claim.fence:
            raise SnapshotContractError("PUBLICATION_CONFLICT")
        if self.before_finish and row.state == "ready":
            callback, self.before_finish = self.before_finish, None
            callback()
        self.records[row.archive_id] = row

    def next_claimable(self, now):
        return next(
            (
                r
                for r in self.records.values()
                if r.state in ("queued", "building")
                and (r.lease_expires_at is None or r.lease_expires_at <= now)
            ),
            None,
        )

    def event(self, identity):
        return self.events.get(identity)

    def append_event(self, event):
        if self.fail_audit:
            raise SnapshotContractError("PUBLICATION_FAILED")
        self.events[event.event_id] = event


class Files:
    def __init__(self, clock):
        self.clock, self.objects = clock, {}
        self.loads = 0
        self.on_read = None
        self.fail_stage = False
        self.fail_exit = False

    @contextmanager
    def stage(self, *, artifact_id, kind, snapshot_id, owner_ref, content, created_at_utc):
        from hashlib import sha256

        if self.fail_stage:
            raise SnapshotContractError("PUBLICATION_FAILED")
        metadata = LocalReportArtifactMetadata(
            artifact_id,
            kind,
            owner_ref,
            snapshot_id,
            "artifact-" + artifact_id,
            sha256(content).hexdigest(),
            len(content),
            created_at_utc,
            created_at_utc + timedelta(days=30),
        )
        if artifact_id in self.objects and self.objects[artifact_id] != (metadata, content):
            raise SnapshotContractError("CONFLICTING_VERSION")
        self.objects[artifact_id] = (metadata, content)
        with self.hold(metadata) as held:
            yield held

    @contextmanager
    def hold(self, metadata):
        self.loads += 1
        if (
            metadata.artifact_id not in self.objects
            or self.objects[metadata.artifact_id][0] != metadata
        ):
            raise SnapshotContractError("MISSING_EVIDENCE")
        active = [True]

        def check():
            if (
                not active[0]
                or not metadata.created_at_utc <= self.clock.now < metadata.expires_at_utc
            ):
                raise SnapshotContractError("NOT_PUBLISHED")

        def read(maximum):
            check()
            if self.on_read:
                callback, self.on_read = self.on_read, None
                callback()
            data = self.objects[metadata.artifact_id][1]
            if len(data) > maximum:
                raise SnapshotContractError("LIMIT_EXCEEDED")
            return data

        held = SimpleNamespace(metadata=metadata, assert_identity=check, read_bytes=read)
        try:
            check()
            yield held
        except BaseException:
            raise
        else:
            check()
            if self.fail_exit:
                raise SnapshotContractError("NOT_PUBLISHED")
        finally:
            active[0] = False


def setup():
    service, repository, authority, artifacts = modules()
    _, _, dataset, context, pubrows, _, clock, writer, reader = publication_setup()
    writer.publish(dataset, 0)

    class Actors:
        actor = principal()

        def current_principal(self, identity):
            if self.actor is None or self.actor.actor_ref != identity:
                raise SnapshotContractError("UNAUTHORIZED")
            return self.actor

    actors = Actors()

    class Parents:
        def lookup(self, snapshot, native=None):
            return pubrows.headers.get(snapshot), pubrows.history.get(snapshot)

    parents = authority.ArchiveDatasetAuthority(
        reader, Parents(), actors=actors, clock=lambda: clock.now
    )
    rows, files = Rows(), Files(clock)
    repo = repository.ArchiveRepository(rows, None, rows, actors=actors, clock=lambda: clock.now)
    control = repository.ArchiveRepository(rows, rows, actors=actors, clock=lambda: clock.now)
    renderer = artifacts.ArchiveRenderer()
    api = service.DashboardArchiveService(
        control, control, parents, files, actors=actors, clock=lambda: clock.now, renderer=renderer
    )
    pump = service.ArchivePump(
        repo, parents, files, actors=actors, clock=lambda: clock.now, renderer=renderer
    )
    from cardbi.local_validation.dashboard.contracts import DashboardQuery, DashboardSelection

    query = DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))
    return SimpleNamespace(
        api=api,
        pump=pump,
        repo=repo,
        rows=rows,
        control=control,
        files=files,
        query=query,
        dataset=dataset,
        actors=actors,
        clock=clock,
        parents=parents,
        pubrows=pubrows,
        renderer=renderer,
    )


def ready():
    env = setup()
    status = env.api.submit(env.query, principal(), "archive-key")
    assert env.pump.tick(env.clock.now)
    assert env.api.get(status.archive_id, principal()).state == "ready"
    return env, status.archive_id


def test_submit_double_click_and_changed_query_key_conflict():
    env = setup()
    one = env.api.submit(env.query, principal(), "same-key")
    assert env.api.submit(env.query, principal(), "same-key") == one
    changed = replace(env.query, selection=replace(env.query.selection, currencies=("USD",)))
    with pytest.raises(SnapshotContractError):
        env.api.submit(changed, principal(), "same-key")
    assert len(env.rows.records) == 1


def test_selected_view_and_archived_bytes_pin_same_query():
    from cardbi.local_validation.dashboard.contracts import query_sha256

    env, identity = ready()
    data = env.api.download(identity, principal(), "download-1")
    assert query_sha256(env.query).encode() in data
    assert b"<script" not in data and b"https://" not in data
    assert len(env.rows.events) == 1
    assert env.api.download(identity, principal(), "download-1") == data
    assert len(env.rows.events) == 1


def test_current_scope_rejected_before_artifact_load():
    env, identity = ready()
    before = env.files.loads
    env.actors.actor = replace(principal(), institution_ids=(AUB,))
    with pytest.raises(SnapshotContractError):
        env.api.download(identity, principal(), "blocked")
    assert env.files.loads == before and env.rows.events == {}


@pytest.mark.parametrize(
    "phase", ["parent", "archive", "artifact", "read", "audit", "revoke", "exit"]
)
def test_expiry_or_revocation_during_work_never_releases_bytes(phase):
    env, identity = ready()
    record = env.rows.records[identity]
    if phase == "parent":
        env.clock.now = env.pubrows.headers[env.query.snapshot_id].expires_at_utc
    elif phase == "archive":
        env.clock.now = record.expires_at_utc
    elif phase == "artifact":
        env.clock.now += timedelta(days=31)
    elif phase == "read":
        env.files.on_read = lambda: setattr(env.clock, "now", record.expires_at_utc)
    elif phase == "revoke":
        env.files.on_read = lambda: setattr(env.actors, "actor", None)
    elif phase == "exit":
        env.files.fail_exit = True
    else:
        original = env.rows.append_event

        def delayed(event):
            original(event)
            env.clock.now = record.expires_at_utc

        env.rows.append_event = delayed
    with pytest.raises(SnapshotContractError):
        env.api.download(identity, principal(), "expire-event")


@pytest.mark.parametrize("mode", ["failure", "unknown-rollback", "unknown-commit"])
def test_audit_commit_or_original_readback_required(mode):
    env, identity = ready()
    if mode == "failure":
        env.rows.fail_audit = True
    else:
        env.rows.unknown = "rollback" if mode == "unknown-rollback" else "commit"
    if mode == "unknown-commit":
        assert env.api.download(identity, principal(), "ambiguous")
        assert len(env.rows.events) == 1
    else:
        with pytest.raises(SnapshotContractError):
            env.api.download(identity, principal(), "ambiguous")


def test_old_ready_bytes_survive_renderer_change_without_rerender():
    env, identity = ready()
    first = env.api.download(identity, principal(), "before")
    env.renderer.spec = lambda: (_ for _ in ()).throw(AssertionError("ready rerender forbidden"))
    assert env.api.download(identity, principal(), "after") == first


def test_stage_failure_does_not_publish_partial_candidate():
    env = setup()
    status = env.api.submit(env.query, principal(), "stage-failure")
    env.files.fail_stage = True
    assert env.pump.tick(env.clock.now)
    assert env.api.get(status.archive_id, principal()).state != "ready"
    with pytest.raises(SnapshotContractError):
        env.api.download(status.archive_id, principal(), "none")


def test_old_fence_and_bare_proof_cannot_complete():
    env = setup()
    env.api.submit(env.query, principal(), "takeover")
    old = env.repo.claim(env.clock.now)
    env.clock.now += timedelta(seconds=31)
    newer = env.repo.claim(env.clock.now)
    assert newer.fence > old.fence
    with pytest.raises(SnapshotContractError):
        env.repo.finish(old, object())
    assert all(r.state != "ready" for r in env.rows.records.values())
