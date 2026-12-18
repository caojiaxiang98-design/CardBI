"""Task7 E: original aggregate holds live through a consumer's closing scope."""

from contextlib import contextmanager
from datetime import timedelta

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
from tests.helpers.local_validation import principal, AUB
from tests.unit.local_validation.test_report_builder import COMMITTED
from tests.unit.local_validation.test_snapshot_reads import published  # noqa: F401


class TrackingArtifacts:
    """Only aggregate storage is doubled; all repository auth/codec is real."""

    def __init__(self, delegate):
        self.delegate = delegate
        self.active = {}
        self.opened = []
        self.closed = []
        self.exit_fault = False

    def stage(self, **kwargs):
        return self.delegate.stage(**kwargs)

    @contextmanager
    def hold(self, metadata):
        try:
            with self.delegate.hold(metadata) as held:
                self.active[metadata.kind] = held
                self.opened.append(metadata.kind)
                try:
                    yield held
                finally:
                    self.active.pop(metadata.kind)
        finally:
            self.closed.append(metadata.kind)
            if self.exit_fault:
                raise OSError("sensitive-provider-close-path")


def repository(state):
    store = TrackingArtifacts(state.store)
    reader = MySqlLocalSnapshotRepository(state.engine, None, store, clock=lambda: state.now)
    return reader, store


def test_both_original_holds_live_until_consumer_transaction_exits(published):  # noqa: F811
    reader, store = repository(published)
    with reader.hold_publication(published.envelope.snapshot_id, principal()) as report:
        from cardbi.local_validation.control_contracts import LocalPublishedReport

        assert type(report) is LocalPublishedReport
        assert report.envelope == published.envelope
        assert report.receipt.revision == 7
        assert set(store.active) == {"report-html", "publication-receipt"}
        original_holds = dict(store.active)
        # Represents the consumer's gate/closing transaction; the port itself
        # does not mutate a foreign job or open a write transaction.
        with published.engine.connect() as connection:
            assert connection is published.engine
            assert store.active == original_holds
            for held in original_holds.values():
                held.assert_identity()
    assert store.active == {}
    assert store.closed == ["publication-receipt", "report-html"]
    assert len(published.trace) == 4  # existing auth once; no reopen/requery on exit


@pytest.mark.parametrize("api", ["resolve", "resolve_html"])
def test_existing_resolvers_share_simultaneously_held_authentication(published, api):  # noqa: F811
    reader, store = repository(published)
    original = store.hold

    @contextmanager
    def checked(metadata):
        with original(metadata) as held:
            if metadata.kind == "publication-receipt":
                assert set(store.active) == {"report-html", "publication-receipt"}
            yield held

    store.hold = checked
    result = getattr(reader, api)(published.envelope.snapshot_id, principal())
    assert result is not None
    assert store.active == {}


@pytest.mark.parametrize("kind", ["report-html", "publication-receipt"])
def test_held_tamper_refuses_success_and_closes_both_descriptors(published, kind):  # noqa: F811
    reader, store = repository(published)
    with pytest.raises(SnapshotContractError):
        with reader.hold_publication(published.envelope.snapshot_id, principal()):
            metadata = store.active[kind].metadata
            published.store.objects[metadata.artifact_id] = metadata, b"tampered-aggregate"
    assert store.active == {} and published.store.active == 0


def test_retention_cannot_expire_during_successful_consumer_scope(published):  # noqa: F811
    reader, store = repository(published)
    with pytest.raises(SnapshotContractError):
        with reader.hold_publication(published.envelope.snapshot_id, principal()):
            published.now = COMMITTED + timedelta(days=30)
    assert store.active == {} and published.store.active == 0


@pytest.mark.parametrize("exit_fault", [False, True])
@pytest.mark.parametrize("failure_kind", ["runtime", "repository", "interrupt"])
def test_original_consumer_error_survives_all_cleanup_faults(published, exit_fault, failure_kind):  # noqa: F811
    from cardbi.local_validation.contracts import LocalErrorCode

    reader, store = repository(published)
    original = (
        LocalRepositoryError(LocalErrorCode.CANCELLED)
        if failure_kind == "repository"
        else KeyboardInterrupt()
        if failure_kind == "interrupt"
        else RuntimeError("consumer-transaction-rollback")
    )
    with pytest.raises(type(original)) as caught:
        with reader.hold_publication(published.envelope.snapshot_id, principal()):
            store.exit_fault = exit_fault
            raise original
    assert caught.value is original
    assert caught.value.__context__ is None
    assert store.active == {} and published.store.active == 0
    assert len(store.closed) == 2


def test_native_exit_fault_is_safe_without_a_consumer_error(published):  # noqa: F811
    reader, store = repository(published)
    with pytest.raises(SnapshotContractError) as caught:
        with reader.hold_publication(published.envelope.snapshot_id, principal()):
            store.exit_fault = True
    assert "sensitive" not in str(caught.value)
    assert caught.value.__context__ is None
    assert len(store.closed) == 2


@pytest.mark.parametrize("actor_kind", ["foreign", "scope"])
def test_unauthorized_holder_never_opens_aggregate_files(published, actor_kind):  # noqa: F811
    from dataclasses import replace

    actor = (
        replace(principal(), actor_ref="foreign")
        if actor_kind == "foreign"
        else replace(principal(), institution_ids=(AUB,))
    )
    reader, store = repository(published)
    with pytest.raises(LocalRepositoryError):
        with reader.hold_publication(published.envelope.snapshot_id, actor):
            pytest.fail("unauthorized publication hold")
    assert store.opened == []


def test_hold_only_reader_needs_no_staging_or_worker_dependency(published):  # noqa: F811
    from types import SimpleNamespace
    from cardbi.local_validation.snapshot_repository import LocalSnapshotWriteContext

    hold_only = SimpleNamespace(hold=published.store.hold)
    reader = MySqlLocalSnapshotRepository(
        published.engine, None, hold_only, clock=lambda: published.now
    )
    with reader.hold_publication(published.envelope.snapshot_id, principal()) as report:
        assert report.envelope == published.envelope
    with pytest.raises(SnapshotContractError):
        MySqlLocalSnapshotRepository(
            published.engine,
            SimpleNamespace(read_fixed=lambda _: None),
            hold_only,
            context=LocalSnapshotWriteContext("job", "owner", 7),
        )


def test_proof_decoder_and_metadata_auth_run_once_before_consumer(published, monkeypatch):  # noqa: F811
    import cardbi.local_validation.snapshot_repository as module

    decoder = module.publication_proof_from_json
    decoded = []

    def counted(content):
        decoded.append(True)
        return decoder(content)

    monkeypatch.setattr(module, "publication_proof_from_json", counted)
    reader, store = repository(published)
    with reader.hold_publication(published.envelope.snapshot_id, principal()):
        assert decoded == [True] and len(published.trace) == 4
        assert set(store.active) == {"report-html", "publication-receipt"}
    assert decoded == [True] and len(published.trace) == 4


def test_retained_report_dto_is_data_not_an_alternate_hold_authority(published):  # noqa: F811
    reader, store = repository(published)
    with reader.hold_publication(published.envelope.snapshot_id, principal()) as report:
        assert len(store.active) == 2
    assert store.active == {}
    queries = len(published.trace)
    with pytest.raises(SnapshotContractError):
        with reader.hold_publication(report, principal()):
            pytest.fail("DTO cannot replace the snapshot ID/held authentication")
    assert len(published.trace) == queries
