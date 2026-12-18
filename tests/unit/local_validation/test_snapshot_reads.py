"""Bounded historical metadata authentication; synthetic store, no DB/RAW/ODS."""

from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.contracts import LocalPublicationReceipt
from cardbi.local_validation.report_artifacts import (
    LocalPublicationProof,
    publication_proof_to_json,
)
from cardbi.local_validation.report_builder import local_report_request_sha256
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.snapshot_repository import (
    MySqlLocalSnapshotRepository,
    LocalSnapshotWriteContext,
    _members_sha,
    prepare_local_snapshot,
)
from tests.helpers.local_validation import principal, AUB
from tests.unit.local_validation.test_report_builder import COMMITTED, GENERATED, FixedReader
from tests.unit.local_validation.test_snapshot_repository import case, SyntheticArtifactStore

READ_TABLES = {
    "local_report_snapshot",
    "local_snapshot_input",
    "local_artifact",
    "local_input_version",
}


def header(receipt):
    reuse, launch = receipt.reuse_key, receipt.reuse_key.launch_key
    return dict(
        input_version_id=receipt.input_version_id,
        receipt_id=receipt.receipt_id,
        attempt_id=receipt.attempt_id,
        mode=launch.mode.value,
        source=launch.source,
        institution_id=launch.institution_id,
        business_date=launch.business_date,
        binding_generation=reuse.binding_generation,
        artifact_sha256=reuse.artifact_sha256,
        capability_sha256=reuse.capability_sha256,
        parser_version=reuse.parser_version,
        dedup_version=reuse.dedup_version,
        raw_sha256=receipt.raw_sha256,
        accepted_content_sha256=receipt.accepted_content_sha256,
        member_sha256=receipt.member_sha256,
        raw_count=receipt.raw_count,
        accepted_count=receipt.accepted_count,
        duplicate_count=receipt.duplicate_count,
        conflict_count=0,
        quarantined_count=0,
        complete=True,
        committed_at_utc=receipt.committed_at_utc,
    )


@pytest.fixture
def published():
    bundle, envelope, job, _ = case()
    prepared = prepare_local_snapshot(envelope, FixedReader(bundle))
    store = SyntheticArtifactStore()
    receipt = LocalPublicationReceipt(
        "a" * 64,
        envelope.snapshot_id,
        envelope.model.request.report_id,
        7,
        prepared.content_sha256,
        GENERATED,
    )
    proof = publication_proof_to_json(
        LocalPublicationProof(
            receipt,
            job.job_id,
            local_report_request_sha256(envelope.request),
            _members_sha(envelope),
        )
    )
    metadata = []
    for artifact_id, kind, content in (
        ("b" * 64, "report-html", prepared.html),
        ("a" * 64, "publication-receipt", proof),
    ):
        with store.stage(
            artifact_id=artifact_id,
            kind=kind,
            snapshot_id=envelope.snapshot_id,
            owner_ref=job.actor_ref,
            content=content,
            created_at_utc=GENERATED,
        ) as held:
            metadata.append(asdict(held.metadata) | {"attempt_id": None})
    snapshot = dict(
        snapshot_id=envelope.snapshot_id,
        job_id=job.job_id,
        report_id=envelope.model.request.report_id,
        mode="local_nonformal",
        contract_version=envelope.contract_version,
        request_sha256=local_report_request_sha256(envelope.request),
        content_sha256=prepared.content_sha256,
        model_json=json.loads(prepared.model_json),
        state="frozen",
        created_at_utc=GENERATED,
        frozen_at_utc=GENERATED,
        publication_receipt_id=receipt.receipt_id,
        published_at_utc=GENERATED,
    )
    rows = dict(
        local_report_snapshot=[snapshot],
        local_artifact=metadata,
        local_snapshot_input=[
            dict(
                snapshot_id=envelope.snapshot_id,
                input_version_id=item.input_version_id,
                member_sha256=item.member_sha256,
                dependencies_sha256=item.dependencies_sha256,
                dependencies_json=json.loads(item.dependencies_json),
            )
            for item in prepared.inputs
        ],
        local_input_version=[header(r) for r in envelope.provenance.receipts],
    )
    trace = []

    class Engine:
        dialect = SimpleNamespace(name="mysql")

        @contextmanager
        def connect(self):
            yield self

        def execute(self, statement):
            assert statement.is_select, "historical reads may not write"
            table = statement.get_final_froms()[0].name
            assert table in READ_TABLES, "historical reads may not read ledger/ODS"
            trace.append(statement)
            values = rows[table]
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(
                    first=lambda: values[0] if values else None, all=lambda: values
                )
            )

    return SimpleNamespace(
        engine=Engine(), store=store, envelope=envelope, rows=rows, trace=trace, now=GENERATED
    )


def test_read_only_constructor_accepts_no_worker_inputs_and_resolves_published(published):
    repository = MySqlLocalSnapshotRepository(
        published.engine, None, published.store, clock=lambda: published.now
    )
    assert repository.resolve(published.envelope.snapshot_id, principal()) == published.envelope
    assert {s.get_final_froms()[0].name for s in published.trace} == READ_TABLES
    query = published.trace[-1]
    ids = next(iter(query.compile().params.values()))
    assert set(ids) == {r.input_version_id for r in published.envelope.provenance.receipts}
    assert len(ids) <= 14


def test_resolve_ignores_current_worker_parser_binding_and_never_rebuilds(published, monkeypatch):
    calls = []

    class CurrentWorkerReader:
        def read_fixed(self, receipts):
            calls.append("RAW/ODS reconstruction forbidden")
            raise RuntimeError("current-parser-or-profile-binding-changed")

    repository = MySqlLocalSnapshotRepository(
        published.engine, CurrentWorkerReader(), published.store, clock=lambda: published.now
    )

    def forbidden(*args, **kwargs):
        calls.append("ledger-or-rebuild-forbidden")
        raise AssertionError("ledger-or-rebuild-forbidden")

    monkeypatch.setattr(repository, "_job", forbidden)
    monkeypatch.setattr(repository._ledger, "_authorize", forbidden)
    monkeypatch.setattr(
        "cardbi.local_validation.report_builder.LocalReportBuilder.build", forbidden
    )
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("tempfile.TemporaryDirectory", forbidden)
    monkeypatch.setattr("tempfile.NamedTemporaryFile", forbidden)
    assert repository.resolve(published.envelope.snapshot_id, principal()) == published.envelope
    assert calls == []


@pytest.mark.parametrize(
    "field",
    [
        "input_version_id",
        "receipt_id",
        "attempt_id",
        "mode",
        "source",
        "institution_id",
        "business_date",
        "binding_generation",
        "artifact_sha256",
        "capability_sha256",
        "parser_version",
        "dedup_version",
        "raw_sha256",
        "accepted_content_sha256",
        "member_sha256",
        "raw_count",
        "accepted_count",
        "duplicate_count",
        "conflict_count",
        "quarantined_count",
        "complete",
        "committed_at_utc",
    ],
)
def test_every_immutable_input_header_field_is_authenticated(published, field):
    row = published.rows["local_input_version"][0]
    value = row[field]
    row[field] = (
        False
        if type(value) is bool
        else value + 1
        if type(value) is int
        else value + timedelta(seconds=1)
        if field == "committed_at_utc"
        else value + timedelta(days=1)
        if field == "business_date"
        else "tampered"
    )
    repository = MySqlLocalSnapshotRepository(
        published.engine, None, published.store, clock=lambda: published.now
    )
    with pytest.raises(SnapshotContractError):
        repository.resolve(published.envelope.snapshot_id, principal())


@pytest.mark.parametrize(
    "bad",
    [
        "missing-header",
        "expired-input",
        "unpublished",
        "member",
        "dependencies",
        "model",
        "proof",
        "actor",
        "scope",
        "creator",
        "owner",
    ],
)
@pytest.mark.parametrize("method", ["resolve", "resolve_html"])
def test_historical_auth_still_denies_missing_corrupt_expired_or_foreign(published, bad, method):
    actor = principal()
    if bad == "missing-header":
        published.rows["local_input_version"].pop()
    elif bad == "expired-input":
        # Artifacts expire GENERATED+30d, one hour later: isolate input retention.
        published.now = COMMITTED + timedelta(days=30)
    elif bad == "unpublished":
        published.rows["local_report_snapshot"][0].update(
            publication_receipt_id=None, published_at_utc=None
        )
        published.rows["local_artifact"].pop()
    elif bad == "member":
        published.rows["local_snapshot_input"][0]["member_sha256"] = "f" * 64
    elif bad == "dependencies":
        published.rows["local_snapshot_input"][0]["dependencies_json"] = []
    elif bad == "model":
        published.rows["local_report_snapshot"][0]["content_sha256"] = "f" * 64
    elif bad == "proof":
        metadata, _ = published.store.objects["a" * 64]
        published.store.objects["a" * 64] = metadata, b"corrupt-proof"
    elif bad == "creator":
        published.rows["local_report_snapshot"][0]["job_id"] = "foreign-creator"
    elif bad == "owner":
        published.rows["local_artifact"][1]["owner_ref"] = "foreign-owner"
    elif bad == "actor":
        actor = replace(actor, actor_ref="foreign")
    else:
        actor = replace(actor, institution_ids=(AUB,))
    repository = MySqlLocalSnapshotRepository(
        published.engine, None, published.store, clock=lambda: published.now
    )
    with pytest.raises((SnapshotContractError, LocalRepositoryError)):
        getattr(repository, method)(published.envelope.snapshot_id, actor)


def test_writer_constructor_still_requires_full_fixed_input_reader(published):
    with pytest.raises(SnapshotContractError):
        MySqlLocalSnapshotRepository(
            published.engine,
            None,
            published.store,
            context=LocalSnapshotWriteContext("job", "owner", 7),
        )


def test_historical_html_returns_exact_stored_bytes_after_renderer_change(published, monkeypatch):
    expected = published.store.objects["b" * 64][1]
    calls = []

    def changed_renderer(*args, **kwargs):
        calls.append("current-renderer")
        return b"different-current-template"

    monkeypatch.setattr("cardbi.local_validation.rendering.render_local_html", changed_renderer)
    monkeypatch.setattr(
        "cardbi.local_validation.snapshot_repository.render_local_html", changed_renderer
    )
    repository = MySqlLocalSnapshotRepository(
        published.engine, None, published.store, clock=lambda: published.now
    )
    assert repository.resolve_html(published.envelope.snapshot_id, principal()) == expected
    assert calls == []
    assert published.store.active == 0


def test_snapshot_metadata_queries_are_bounded_even_for_corrupt_extra_rows(published):
    repository = MySqlLocalSnapshotRepository(
        published.engine, None, published.store, clock=lambda: published.now
    )
    repository.resolve(published.envelope.snapshot_id, principal())
    for statement in published.trace:
        table = statement.get_final_froms()[0].name
        if table in ("local_snapshot_input", "local_artifact"):
            assert statement._limit_clause is not None
            assert statement._limit_clause.value == (15 if table == "local_snapshot_input" else 3)


def test_read_only_without_inputs_cannot_publish_or_connect(published):
    repository = MySqlLocalSnapshotRepository(published.engine, None, published.store)
    with pytest.raises(LocalRepositoryError):
        repository.publish(published.envelope, 0)
    assert published.trace == []
