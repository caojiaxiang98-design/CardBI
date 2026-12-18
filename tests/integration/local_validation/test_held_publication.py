"""Controller-only native aggregate holds around a real gated consumer TX.

No source/SQL execution by this worker. Typed synthetic ACL facts, actual file
provider and Task5 synthetic-input publisher when parent executes the fixture.
The consumer audit is test-only: no cross-job success association is invented.
"""

from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactReader
from cardbi.local_validation.schema import QUEUE_GATE_ID, local_event
from cardbi.local_validation.settings import LocalReportReadSettings
from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
from tests.helpers.local_validation import principal
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- fixture registration
    inputs_dependencies,  # noqa: F401 -- fixture registration
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401
from tests.integration.local_validation.test_snapshot_file_artifacts import (
    protected_artifacts,  # noqa: F401 -- fixture registration
    publisher,
)
from tests.unit.local_validation.test_storage import safe_facts

pytestmark = pytest.mark.integration


class TrackedReader:
    """Observe public native holds; no Worker settings, stage or private paths."""

    def __init__(self, delegate):
        self.delegate = delegate
        self.active = {}
        self.closed = []
        self.in_consumer_tx = False

    @contextmanager
    def hold(self, metadata):
        assert not self.in_consumer_tx, "file authentication must precede closing SQL"
        with self.delegate.hold(metadata) as held:
            self.active[metadata.kind] = held
            try:
                yield held
            finally:
                self.closed.append(held)
                self.active.pop(metadata.kind)


@pytest.mark.parametrize("outcome", ["commit", "rollback", "acl-exit"])
def test_original_native_holds_survive_gated_consumer_and_exit(
    snapshots,  # noqa: F811 -- imported pytest fixture
    protected_artifacts,  # noqa: F811 -- imported pytest fixture
    monkeypatch,
    outcome,
):
    store, _, clock, acl = protected_artifacts
    snapshots.collect_synthetic()
    writer, original = publisher(snapshots, store, clock, generation=1)
    receipt = writer.publish(original, 0)
    newer, current = publisher(snapshots, store, clock, generation=2)
    newer.publish(current, 1)  # held publication may be historical, not current
    pointer = snapshots.pointer()
    settings = store.provider.settings  # public test setup, never passed into reader

    def facts(path):
        return replace(safe_facts(path), protected=True, owner_can_read=acl["allow"])

    aggregate_reader = TrackedReader(
        ProtectedLocalReportArtifactReader(
            LocalReportReadSettings(settings.storage_root, settings.report_root, settings.policy),
            acl_reader=facts,
            clock=lambda: clock[0],
        )
    )
    reader = MySqlLocalSnapshotRepository(
        snapshots.engine, None, aggregate_reader, clock=lambda: clock[0]
    )

    def forbidden(*args, **kwargs):
        pytest.fail("held history attempted Worker/source/rebuild/current rendering")

    monkeypatch.setattr(snapshots.inputs, "read_fixed", forbidden)
    monkeypatch.setattr(
        "cardbi.local_validation.report_builder.LocalReportBuilder.build", forbidden
    )
    monkeypatch.setattr("cardbi.local_validation.snapshot_repository.render_local_html", forbidden)
    marker = uuid4().hex
    original_error = RuntimeError("synthetic-consumer-rollback")

    def consume():
        with reader.hold_publication(original.snapshot_id, principal()) as publication:
            assert publication.envelope == original and publication.receipt == receipt
            originals = dict(aggregate_reader.active)
            assert set(originals) == {"report-html", "publication-receipt"}
            try:
                with snapshots.engine.begin() as connection:
                    aggregate_reader.in_consumer_tx = True
                    assert (
                        connection.execute(
                            select(local_event.c.event_id)
                            .where(
                                local_event.c.event_id == QUEUE_GATE_ID,
                            )
                            .with_for_update()
                        ).scalar_one()
                        == QUEUE_GATE_ID
                    )
                    assert aggregate_reader.active == originals
                    # No production completion or creator guard is changed. This
                    # marker proves actual commit/rollback and resource lifetime.
                    connection.execute(
                        local_event.insert().values(
                            event_id=marker,
                            actor_ref=principal().actor_ref,
                            action="synthetic_held_consumer",
                            object_ref=original.snapshot_id,
                            correlation_id=marker,
                            safe_code=None,
                            occurred_at_utc=clock[0],
                        )
                    )
                    if outcome == "rollback":
                        acl["allow"] = False  # cleanup faults cannot replace original error
                        raise original_error
            finally:
                aggregate_reader.in_consumer_tx = False
            assert aggregate_reader.active == originals
            if outcome == "acl-exit":
                acl["allow"] = False

    if outcome == "commit":
        consume()
    elif outcome == "rollback":
        with pytest.raises(RuntimeError) as caught:
            consume()
        assert caught.value is original_error
    else:
        with pytest.raises(SnapshotContractError):
            consume()
    assert aggregate_reader.active == {} and len(aggregate_reader.closed) == 2
    for held in aggregate_reader.closed:
        with pytest.raises(SnapshotContractError):
            held.assert_identity()  # original native descriptors are no longer usable
    with snapshots.engine.connect() as connection:
        durable = connection.execute(
            select(local_event.c.event_id).where(
                local_event.c.event_id == marker,
            )
        ).scalar_one_or_none()
    assert (durable is not None) == (outcome != "rollback")
    # An exit check cannot undo an already committed SQL transaction. The caller
    # must inspect durable effects before deciding what to do after such a fault.
    assert snapshots.pointer() == pointer
