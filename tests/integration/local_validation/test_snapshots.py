"""Controller-only real MySQL snapshot cases; worker may COLLECT, never execute.

Task5's actual producer/read_fixed is used, with synthetic source authority.
The artifact double is explicitly non-durable: this is NOT protected-provider
acceptance. No fixture body runs during collection.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError

from cardbi.contracts.report_input import DateWindow, SnapshotContractError
from cardbi.local_validation.contracts import LocalPolicy, LocalReportSpec
from cardbi.local_validation.report_builder import LocalReportBuilder, local_report_request_sha256
from cardbi.local_validation.repository import (
    LocalRepositoryError,
    MySqlLocalJobRepository,
    _reuse_values,
)
from cardbi.local_validation.schema import (
    local_artifact,
    local_job,
    local_job_filter,
    local_job_unit,
    local_plan,
    local_report_pointer,
    local_report_snapshot,
    local_snapshot_input,
)
from cardbi.local_validation.serialization import local_report_envelope_to_json
from cardbi.local_validation.snapshot_repository import (
    LocalSnapshotWriteContext,
    MySqlLocalSnapshotRepository,
)
from tests.helpers.local_validation import AUB, SWIFTPASS, NOW, filters, principal
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- explicit fixture registration
    inputs_dependencies,  # noqa: F401 -- explicit fixture registration
)
from tests.unit.local_validation.test_snapshot_repository import SyntheticArtifactStore

pytestmark = pytest.mark.integration


def _snapshot_spec(*, comparison=False, observed_currency=False):
    # Comparison eligibility needs continuous periods AND an explicit currency
    # population. Empty producer rows establish neither condition by themselves.
    current = DateWindow(date(2026, 10, 17 if comparison else 18), date(2026, 10, 18))
    previous = DateWindow(date(2026, 10, 15), date(2026, 10, 16)) if comparison else None
    selected = (
        replace(filters(current), currencies=("USD",)) if observed_currency else filters(current)
    )
    return LocalReportSpec(current, previous, (AUB, SWIFTPASS), selected)


@pytest.fixture
def snapshots(inputs_case):  # noqa: F811 -- pytest-injected imported fixture
    engine, inputs, _, register = inputs_case
    store = SyntheticArtifactStore()

    class Case:
        def __init__(self):
            self.engine, self.inputs, self.store = engine, inputs, store
            self.receipts = ()

        def collect_synthetic(self, *, empty=False, comparison=False, observed_currency=False):
            request = _snapshot_spec(comparison=comparison, observed_currency=observed_currency)
            self.receipts = tuple(
                inputs.commit(
                    register(
                        day=key.business_date,
                        institution=key.institution_id,
                        # The positive control has actual USD current-period
                        # rows; comparison-period source receipts remain zero.
                        empty=empty
                        and not (
                            observed_currency
                            and request.window.start <= key.business_date <= request.window.end
                        ),
                        trace=f"synthetic-{key.institution_id}-{key.business_date.day}",
                    )
                )
                for key in request.launch_keys
            )

        def make(self, *, generation=1, comparison=False, observed_currency=False):
            request = _snapshot_spec(comparison=comparison, observed_currency=observed_currency)
            current, previous = request.window, request.comparison_window
            generated = NOW + timedelta(seconds=generation)
            envelope = LocalReportBuilder(inputs).build(
                self.receipts,
                request,
                generated_at_utc=generated,
            )
            job_id, plan_id = uuid4().hex, uuid4().hex
            reuse = self.receipts[0].reuse_key
            with engine.begin() as connection:
                connection.execute(
                    local_plan.insert().values(
                        plan_id=plan_id,
                        actor_ref=principal().actor_ref,
                        request_sha256=local_report_request_sha256(request),
                        plan_sha256="a" * 64,
                        coverage_generation="synthetic",
                        coverage_state_sha256="b" * 64,
                        binding_generation=reuse.binding_generation,
                        artifact_sha256=reuse.artifact_sha256,
                        capability_sha256=reuse.capability_sha256,
                        policy_version=LocalPolicy().version,
                        timeout_seconds=1800,
                        window_start=current.start,
                        window_end=current.end,
                        comparison_start=previous.start if previous else None,
                        comparison_end=previous.end if previous else None,
                        created_at_utc=NOW,
                        expires_at_utc=NOW + timedelta(minutes=10),
                        confirmed_at_utc=NOW,
                    )
                )
                connection.execute(
                    local_job.insert().values(
                        job_id=job_id,
                        plan_id=plan_id,
                        actor_ref=principal().actor_ref,
                        idempotency_key_sha256=uuid4().hex.ljust(64, "0"),
                        state="running",
                        stage="publishing",
                        cancel_requested=False,
                        owner_token="synthetic-owner",
                        worker_id="synthetic-worker",
                        fencing_token=7,
                        lease_expires_at_utc=NOW + timedelta(hours=1),
                        created_at_utc=NOW,
                    )
                )
                for institution in (AUB, SWIFTPASS):
                    connection.execute(
                        local_job_filter.insert().values(
                            plan_id=plan_id,
                            job_id=job_id,
                            dimension="institution",
                            institution_id="",
                            value=institution,
                        )
                    )
                for currency in request.filters.currencies:
                    connection.execute(
                        local_job_filter.insert().values(
                            plan_id=plan_id,
                            job_id=job_id,
                            dimension="currency",
                            institution_id="",
                            value=currency,
                        )
                    )
                for index, receipt in enumerate(self.receipts):
                    connection.execute(
                        local_job_unit.insert().values(
                            unit_id=uuid4().hex,
                            plan_id=plan_id,
                            job_id=job_id,
                            sequence=index,
                            **_reuse_values(receipt.reuse_key),
                            input_version_id=receipt.input_version_id,
                        )
                    )
            repository = MySqlLocalSnapshotRepository(
                engine,
                inputs,
                store,
                context=LocalSnapshotWriteContext(job_id, "synthetic-owner", 7),
                clock=lambda: NOW + timedelta(minutes=1),
            )
            return repository, envelope, job_id

        def pointer(self):
            with engine.connect() as connection:
                row = connection.execute(select(local_report_pointer)).mappings().first()
            return dict(row) if row else None

    return Case()


def test_snapshots_publish_actual_fixed_inputs_and_exact_replay(snapshots):
    snapshots.collect_synthetic()
    repository, envelope, _ = snapshots.make()
    receipt = repository.publish(envelope, 0)
    assert receipt.revision == 1
    assert repository.publish(envelope, 0) == receipt
    assert local_report_envelope_to_json(repository.resolve(envelope.snapshot_id, principal())) == (
        local_report_envelope_to_json(envelope)
    )
    with snapshots.engine.connect() as connection:
        row = connection.execute(select(local_report_snapshot)).mappings().one()
        assert row["request_sha256"] == local_report_request_sha256(envelope.request)
        assert row["content_sha256"] == receipt.content_sha256
        assert (
            connection.execute(select(func.count()).select_from(local_snapshot_input)).scalar_one()
            == 2
        )
        assert (
            connection.execute(
                select(func.count())
                .select_from(local_artifact)
                .where(
                    local_artifact.c.kind == "publication-receipt",
                )
            ).scalar_one()
            == 1
        )
    assert snapshots.store.active == 0


def test_snapshots_historical_revision_and_bytes_survive_pointer_move(snapshots):
    snapshots.collect_synthetic()
    first, old, _ = snapshots.make(generation=1)
    old_receipt = first.publish(old, 0)
    second, new, _ = snapshots.make(generation=2)
    new_receipt = second.publish(new, 1)
    assert old.model.request.report_id == new.model.request.report_id
    assert old.snapshot_id != new.snapshot_id
    assert new_receipt.revision == 2
    assert first.publish(old, 0) == old_receipt
    assert first.resolve(old.snapshot_id, principal()) == old
    assert snapshots.pointer()["snapshot_id"] == new.snapshot_id


@pytest.mark.parametrize("kind", ["report-html", "publication-receipt"])
def test_snapshots_artifact_failure_never_promotes_staged_or_frozen_state(snapshots, kind):
    snapshots.collect_synthetic()
    first, old, _ = snapshots.make()
    first.publish(old, 0)
    pointer = snapshots.pointer()
    second, new, _ = snapshots.make(generation=2)
    snapshots.store.fail_kind = kind
    with pytest.raises(SnapshotContractError):
        second.publish(new, 1)
    assert snapshots.pointer() == pointer
    with pytest.raises(SnapshotContractError):
        second.resolve(new.snapshot_id, principal())
    assert first.resolve(old.snapshot_id, principal()) == old


def test_snapshots_two_publishers_same_revision_one_winner(snapshots, monkeypatch):
    snapshots.collect_synthetic()
    a, first, _ = snapshots.make(generation=1)
    b, second, _ = snapshots.make(generation=2)
    barrier = Barrier(2)
    for repository in (a, b):
        original = repository._cas

        def wait_then_cas(*args, original=original):
            barrier.wait(timeout=20)
            return original(*args)

        monkeypatch.setattr(repository, "_cas", wait_then_cas)

    def publish(repository, envelope):
        try:
            return repository.publish(envelope, 0)
        except SnapshotContractError as error:
            assert error.code == "PUBLICATION_CONFLICT"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(publish, a, first)
        fb = pool.submit(publish, b, second)
        results = [fa.result(timeout=30), fb.result(timeout=30)]
    assert sum(result is not None for result in results) == 1
    assert snapshots.pointer()["revision"] == 1


def test_snapshots_older_generation_cannot_overwrite_newer_even_with_current_revision(snapshots):
    snapshots.collect_synthetic()
    old_repo, old, _ = snapshots.make(generation=1)
    new_repo, new, _ = snapshots.make(generation=2)
    new_repo.publish(new, 0)
    with pytest.raises(SnapshotContractError, match="PUBLICATION_CONFLICT"):
        old_repo.publish(old, 1)
    assert snapshots.pointer()["snapshot_id"] == new.snapshot_id


def test_snapshots_cancel_inside_cas_and_preserve_post_commit_completion(snapshots, monkeypatch):
    snapshots.collect_synthetic()
    repository, envelope, job_id = snapshots.make()
    original = repository._cas

    def cancel_before_cas(*args):
        MySqlLocalJobRepository(snapshots.engine).request_cancel(job_id, principal())
        return original(*args)

    monkeypatch.setattr(repository, "_cas", cancel_before_cas)
    with pytest.raises(LocalRepositoryError):
        repository.publish(envelope, 0)
    assert snapshots.pointer() is None
    with pytest.raises(SnapshotContractError):
        repository.resolve(envelope.snapshot_id, principal())
    next_repo, next_envelope, next_job = snapshots.make(generation=2)
    receipt = next_repo.publish(next_envelope, 0)
    job = MySqlLocalJobRepository(snapshots.engine).request_cancel(next_job, principal())
    assert job.state.value == "succeeded"
    assert job.publication_receipt_id == receipt.receipt_id


@pytest.mark.parametrize("phase", ["freeze", "cas"])
def test_snapshots_unknown_commit_fresh_read_returns_durable_identity(
    snapshots, monkeypatch, phase
):
    snapshots.collect_synthetic()
    repository, envelope, _ = snapshots.make()
    original = snapshots.engine.dialect.do_commit
    fired, commits = [], []

    def lost_ack(dbapi_connection):
        original(dbapi_connection)
        commits.append(True)
        if len(commits) == (1 if phase == "freeze" else 2):
            import pymysql

            fired.append(True)
            raise pymysql.err.OperationalError(2013, "synthetic-ack-loss")

    monkeypatch.setattr(snapshots.engine.dialect, "do_commit", lost_ack)
    receipt = repository.publish(envelope, 0)
    assert fired and len(commits) == 2  # no blind write replay
    assert repository.publish(envelope, 0) == receipt
    assert repository.resolve(envelope.snapshot_id, principal()) == envelope


@pytest.mark.parametrize("number", [1205, 1213])
def test_snapshots_whole_freeze_transaction_rolls_back_then_bounded_retry(snapshots, number):
    snapshots.collect_synthetic()
    repository, envelope, _ = snapshots.make()
    fired = []

    def interrupt(connection, cursor, statement, parameters, context, executemany):
        if "INSERT INTO local_snapshot_input" in statement and not fired:
            fired.append(True)
            raise OperationalError(statement, parameters, Exception(number, "synthetic-lock-fault"))

    event.listen(snapshots.engine, "before_cursor_execute", interrupt)
    try:
        receipt = repository.publish(envelope, 0)
    finally:
        event.remove(snapshots.engine, "before_cursor_execute", interrupt)
    assert fired and receipt.revision == 1
    with snapshots.engine.connect() as connection:
        assert (
            connection.execute(select(func.count()).select_from(local_report_snapshot)).scalar_one()
            == 1
        )


@pytest.mark.parametrize(
    "bad", ["foreign-job", "full-request", "unit-member", "snapshot-member", "actor", "scope"]
)
def test_snapshots_reject_foreign_job_request_members_and_reader_scope(snapshots, bad):
    snapshots.collect_synthetic()
    repository, envelope, job_id = snapshots.make()
    if bad == "foreign-job":
        another, _, _ = snapshots.make(generation=2)
        repository.publish(envelope, 0)
        with pytest.raises(SnapshotContractError):
            another.publish(envelope, 0)
        assert another.resolve(envelope.snapshot_id, principal()) == envelope
        return
    if bad in ("full-request", "unit-member"):
        with snapshots.engine.begin() as connection:
            plan_id = connection.execute(
                select(local_job.c.plan_id).where(local_job.c.job_id == job_id)
            ).scalar_one()
            if bad == "full-request":
                connection.execute(
                    local_plan.update()
                    .where(local_plan.c.plan_id == plan_id)
                    .values(request_sha256="f" * 64)
                )
            else:
                connection.execute(
                    local_job_unit.update()
                    .where(local_job_unit.c.plan_id == plan_id)
                    .values(input_version_id=None)
                )
        with pytest.raises((SnapshotContractError, LocalRepositoryError)):
            repository.publish(envelope, 0)
        assert snapshots.pointer() is None
        return
    repository.publish(envelope, 0)
    actor = principal()
    if bad == "snapshot-member":
        with snapshots.engine.begin() as connection:
            connection.execute(local_snapshot_input.update().values(member_sha256="f" * 64))
    elif bad == "actor":
        actor = replace(actor, actor_ref="foreign")
    else:
        actor = replace(actor, institution_ids=(AUB,))
    with pytest.raises((SnapshotContractError, LocalRepositoryError)):
        repository.resolve(envelope.snapshot_id, actor)


@pytest.mark.parametrize("observed_currency", [False, True])
def test_snapshots_genuine_zero_and_complete_period_coverage(snapshots, observed_currency):
    snapshots.collect_synthetic(empty=True, comparison=True, observed_currency=observed_currency)
    repository, envelope, _ = snapshots.make(comparison=True, observed_currency=observed_currency)
    repository.publish(envelope, 0)
    result = repository.resolve(envelope.snapshot_id, principal())
    assert result.model.coverage.current_complete and result.model.coverage.continuous
    assert result.model.coverage.comparison_complete is observed_currency
    assert all(cell.state.value == "available" for cell in result.model.coverage.cells)
    assert len(result.model.coverage.cells) == 8
    for receipt in result.provenance.receipts:
        is_current = result.request.window.start <= receipt.reuse_key.launch_key.business_date
        assert receipt.accepted_count == (1 if observed_currency and is_current else 0)
    if not observed_currency:
        assert "COMPARISON_INCOMPLETE" in result.model.coverage.reason_codes


@pytest.mark.parametrize("phase", ["validation", "freeze", "cas"])
def test_snapshots_each_failed_stage_preserves_previous_published_bytes(snapshots, phase):
    snapshots.collect_synthetic()
    first, old, _ = snapshots.make(generation=1)
    first.publish(old, 0)
    old_bytes = local_report_envelope_to_json(first.resolve(old.snapshot_id, principal()))
    pointer = snapshots.pointer()
    second, new, _ = snapshots.make(generation=2)
    fired = []
    if phase == "validation":
        chapter = replace(new.model.chapters[0], title="synthetic-forged-chapter")
        new = replace(new, model=replace(new.model, chapters=(chapter, *new.model.chapters[1:])))

    def interrupt(connection, cursor, statement, parameters, context, executemany):
        target = (
            "INSERT INTO local_snapshot_input"
            if phase == "freeze"
            else "UPDATE local_report_pointer"
        )
        if phase != "validation" and target in statement and not fired:
            fired.append(True)
            raise OperationalError(statement, parameters, Exception(1142, "synthetic-stage-fault"))

    event.listen(snapshots.engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises((SnapshotContractError, LocalRepositoryError)):
            second.publish(new, 1)
    finally:
        event.remove(snapshots.engine, "before_cursor_execute", interrupt)
    assert bool(fired) == (phase != "validation")
    assert snapshots.pointer() == pointer
    assert local_report_envelope_to_json(first.resolve(old.snapshot_id, principal())) == old_bytes
    with pytest.raises(SnapshotContractError):
        second.resolve(new.snapshot_id, principal())
    with snapshots.engine.connect() as connection:
        assert (
            connection.execute(
                select(func.count())
                .select_from(local_artifact)
                .where(
                    local_artifact.c.kind == "publication-receipt",
                )
            ).scalar_one()
            == 1
        )
