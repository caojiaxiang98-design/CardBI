"""Controller-only actual file-provider + MySQL publication integration.

Native aggregate file holds, typed SYNTHETIC ACL facts, synthetic Task5 source.
No private provider filenames are reopened; storage is accessed via stage/hold.
This is not production ACL or real-source acceptance. Worker may collect only.
"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import event, func, select

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactStore
from cardbi.local_validation.report_artifacts import (
    publication_proof_from_json,
    read_held_report_artifact,
)
from cardbi.local_validation.rendering import render_local_html
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.schema import local_artifact, local_report_snapshot
from cardbi.local_validation.settings import LocalSettings
from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
from tests.helpers.local_validation import NOW, principal
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- explicit fixture registration
    inputs_dependencies,  # noqa: F401 -- explicit fixture registration
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401
from tests.integration.local_validation.test_permissions import _role_engine, _denied
from tests.unit.local_validation.test_settings import environment
from tests.unit.local_validation.test_storage import abundant_space, safe_facts

pytestmark = pytest.mark.integration


class RecordingArtifactStore:
    """Observe public metadata only; all storage/holds delegate to real provider."""

    def __init__(self, provider):
        self.provider = provider
        self.staged = []

    @contextmanager
    def stage(self, **kwargs):
        with self.provider.stage(**kwargs) as held:
            self.staged.append(held.metadata)
            yield held

    def hold(self, metadata):
        return self.provider.hold(metadata)


@pytest.fixture
def protected_artifacts(tmp_path):
    # Settings validation only: create aggregate storage roots, NOT profile,
    # executable, capability, RAW or provider-private object files.
    settings = LocalSettings.from_env(environment(tmp_path))
    for directory in settings.storage_roots:
        directory.mkdir(parents=True, exist_ok=True)
    clock = [NOW + timedelta(minutes=1)]
    acl = {"allow": True}

    def facts(path):
        return replace(safe_facts(path), protected=True, owner_can_read=acl["allow"])

    def fresh_provider():
        return ProtectedLocalReportArtifactStore(
            settings, acl_reader=facts, free_bytes=abundant_space, clock=lambda: clock[0]
        )

    return RecordingArtifactStore(fresh_provider()), fresh_provider, clock, acl


def publisher(scenario, store, clock, *, generation):
    # Reuse the fixture's durable job/envelope setup ONLY; never publish through
    # its memory artifact double. The actual publisher below receives real files.
    template, envelope, _ = scenario.make(generation=generation)
    return MySqlLocalSnapshotRepository(
        scenario.engine, scenario.inputs, store, context=template.context, clock=lambda: clock[0]
    ), envelope


def test_real_artifacts_read_role_history_exact_html_restart_auth_acl_and_expiry(
    snapshots,  # noqa: F811 -- imported pytest fixture
    protected_artifacts,
    monkeypatch,
):
    store, restart, clock, acl = protected_artifacts
    snapshots.collect_synthetic()
    writer, old = publisher(snapshots, store, clock, generation=1)
    expected_html = render_local_html(old)
    old_receipt = writer.publish(old, 0)
    newer, current = publisher(snapshots, store, clock, generation=2)
    newer.publish(current, 1)
    assert writer.publish(old, 0) == old_receipt
    old_html = next(
        m for m in store.staged if m.kind == "report-html" and m.snapshot_id == old.snapshot_id
    )
    assert old_html.content_sha256 != old_receipt.content_sha256
    with restart().hold(old_html) as held:
        assert read_held_report_artifact(held, old_html, clock[0]) == expected_html

    def forbidden(*args, **kwargs):
        pytest.fail("historical read tried current source/parser/renderer work")

    monkeypatch.setattr(snapshots.inputs, "read_fixed", forbidden)
    monkeypatch.setattr("cardbi.local_validation.snapshot_repository.render_local_html", forbidden)
    monkeypatch.setattr(
        "cardbi.local_validation.report_builder.LocalReportBuilder.build", forbidden
    )
    monkeypatch.setattr("subprocess.Popen", forbidden)
    # Missing role URL is an explicit prerequisite failure via the existing helper.
    with _role_engine("READ") as engine:
        reader = MySqlLocalSnapshotRepository(engine, None, restart(), clock=lambda: clock[0])
        assert reader.resolve(old.snapshot_id, principal()) == old
        assert reader.resolve_html(old.snapshot_id, principal()) == expected_html
        assert reader.resolve(current.snapshot_id, principal()) == current
        with pytest.raises(LocalRepositoryError):
            reader.resolve_html(old.snapshot_id, replace(principal(), actor_ref="foreign"))
        acl["allow"] = False
        with pytest.raises(SnapshotContractError):
            reader.resolve_html(old.snapshot_id, principal())
        acl["allow"] = True
        # Neither provider restart nor reads renew original retained metadata.
        clock[0] = old_html.expires_at_utc
        with pytest.raises(SnapshotContractError):
            with restart().hold(old_html):
                pytest.fail("expired original HTML was renewed")
        with pytest.raises(SnapshotContractError):
            reader.resolve_html(old.snapshot_id, principal())


def test_real_completed_receipt_file_after_cas_failure_is_not_publication_authority(
    snapshots,  # noqa: F811 -- imported pytest fixture
    protected_artifacts,
):
    store, restart, clock, _ = protected_artifacts
    snapshots.collect_synthetic()
    first, old = publisher(snapshots, store, clock, generation=1)
    first.publish(old, 0)
    pointer = snapshots.pointer()
    second, failed = publisher(snapshots, store, clock, generation=2)
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        second.publish(failed, 0)  # deliberately stale revision; file already staged
    orphan = next(
        m
        for m in store.staged
        if m.kind == "publication-receipt" and m.snapshot_id == failed.snapshot_id
    )
    with restart().hold(orphan) as held:
        proof = publication_proof_from_json(read_held_report_artifact(held, orphan, clock[0]))
        assert proof.receipt.snapshot_id == failed.snapshot_id
    assert snapshots.pointer() == pointer
    with snapshots.engine.connect() as connection:
        row = (
            connection.execute(
                select(local_report_snapshot).where(
                    local_report_snapshot.c.snapshot_id == failed.snapshot_id,
                )
            )
            .mappings()
            .one()
        )
        assert row["publication_receipt_id"] is None and row["published_at_utc"] is None
        assert (
            connection.execute(
                select(func.count())
                .select_from(local_artifact)
                .where(
                    local_artifact.c.snapshot_id == failed.snapshot_id,
                    local_artifact.c.kind == "publication-receipt",
                )
            ).scalar_one()
            == 0
        )
    # A physically complete, protected proof file still cannot promote itself.
    reader = MySqlLocalSnapshotRepository(snapshots.engine, None, restart(), clock=lambda: clock[0])
    with pytest.raises(SnapshotContractError):
        reader.resolve(failed.snapshot_id, principal())
    with pytest.raises(SnapshotContractError):
        reader.resolve_html(failed.snapshot_id, principal())
    assert reader.resolve(old.snapshot_id, principal()) == old


def test_worker_role_publishes_real_artifacts_without_setup_engine_authority(
    snapshots,  # noqa: F811 -- imported pytest fixture
    inputs_dependencies,  # noqa: F811 -- imported pytest fixture
    protected_artifacts,
    monkeypatch,
):
    store, restart, clock, _ = protected_artifacts
    # Ordinary identity is setup ONLY: authenticated synthetic input commits,
    # confirmed publishing job, trusted context and immutable envelope.
    snapshots.collect_synthetic()
    template, envelope, _ = snapshots.make(generation=1)
    expected_html = render_local_html(envelope)
    observed = set()

    def ordinary_forbidden(*args, **kwargs):
        pytest.fail("publication borrowed ordinary setup SQL/input-reader authority")

    def worker_queries(connection, cursor, statement, parameters, context, executemany):
        for table in ("local_input_member", "local_ods_row_version"):
            if table in statement.lower():
                observed.add(table)
        compiled = context.compiled
        if compiled is not None:
            operation = compiled.statement
            table = getattr(operation, "table", None)
            if table is not None and (operation.is_insert or operation.is_update):
                observed.add(table.name)

    monkeypatch.setattr(snapshots.inputs, "read_fixed", ordinary_forbidden)
    event.listen(snapshots.engine, "before_cursor_execute", ordinary_forbidden)
    try:
        with _role_engine("WORKER") as worker_engine:
            worker_inputs = inputs_dependencies.repository(worker_engine)
            writer = MySqlLocalSnapshotRepository(
                worker_engine,
                worker_inputs,
                store,
                context=template.context,
                clock=lambda: clock[0],
            )
            event.listen(worker_engine, "before_cursor_execute", worker_queries)
            try:
                receipt = writer.publish(envelope, 0)
            finally:
                event.remove(worker_engine, "before_cursor_execute", worker_queries)
            assert receipt.snapshot_id == envelope.snapshot_id and receipt.revision == 1
            assert {
                "local_input_member",
                "local_ods_row_version",
                "local_report_snapshot",
                "local_snapshot_input",
                "local_report_pointer",
                "local_artifact",
            } <= observed
            with worker_engine.connect() as connection:
                _denied(connection, "UPDATE local_input_version SET raw_count=raw_count WHERE 1=0")
        with _role_engine("READ") as read_engine:
            reader = MySqlLocalSnapshotRepository(
                read_engine, None, restart(), clock=lambda: clock[0]
            )
            assert reader.resolve_html(envelope.snapshot_id, principal()) == expected_html
    finally:
        event.remove(snapshots.engine, "before_cursor_execute", ordinary_forbidden)
