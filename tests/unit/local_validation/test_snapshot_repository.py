"""Synthetic snapshot preparation; no DB, protected files or publication authority."""

from dataclasses import replace
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
import importlib

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.contracts import (
    LocalJob,
    LocalJobState,
    LocalPlan,
    LocalPolicy,
    LocalStage,
    LocalUnit,
)
from cardbi.local_validation.report_builder import local_report_request_sha256
from cardbi.local_validation.serialization import local_report_envelope_to_json
from tests.helpers.local_validation import principal
from tests.unit.local_validation.test_report_builder import (
    COMMITTED,
    GENERATED,
    FixedReader,
    builder,
    fixture,
    spec,
)


def api():
    return importlib.import_module("cardbi.local_validation.snapshot_repository")


def case():
    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    units = tuple(LocalUnit(f"unit-{i}", r.reuse_key, i, r) for i, r in enumerate(receipts))
    reuse = receipts[0].reuse_key
    plan = LocalPlan(
        "plan",
        principal().actor_ref,
        spec(),
        local_report_request_sha256(spec()),
        "coverage",
        reuse.binding_generation,
        reuse.artifact_sha256,
        reuse.capability_sha256,
        LocalPolicy(),
        units,
        COMMITTED,
        GENERATED + timedelta(hours=2),
        "a" * 64,
    )
    job = LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        spec(),
        plan.policy,
        LocalJobState.RUNNING,
        LocalStage.PUBLISHING,
        units,
        COMMITTED,
        owner_token="owner",
        worker_id="worker",
        fencing_token=7,
        lease_expires_at_utc=GENERATED + timedelta(minutes=5),
    )
    return bundle, envelope, job, plan


def test_preparation_reauthenticates_receipts_and_freezes_exact_codec_and_html():
    bundle, envelope, _, _ = case()
    seen = []

    class Reader:
        def read_fixed(self, receipts):
            seen.append(receipts)
            return bundle

    prepared = api().prepare_local_snapshot(envelope, Reader())
    assert seen == [envelope.provenance.receipts]
    assert prepared.model_json == local_report_envelope_to_json(envelope)
    assert prepared.content_sha256 == sha256(prepared.model_json).hexdigest()
    assert prepared.html_sha256 == sha256(prepared.html).hexdigest()
    assert prepared.html_sha256 != prepared.content_sha256
    assert b"local_nonformal" in prepared.html
    assert len(prepared.inputs) == 4
    assert {r.input_version_id: r.member_sha256 for r in prepared.inputs} == {
        r.input_version_id: r.member_sha256 for r in envelope.provenance.receipts
    }
    assert len({r.dependencies_sha256 for r in prepared.inputs}) == 1


def test_preparation_rejects_changed_authenticated_base_not_just_client_structure():
    bundle, envelope, _, _ = case()
    other, _ = fixture(empty=True)
    with pytest.raises(SnapshotContractError):
        api().prepare_local_snapshot(envelope, FixedReader(other))
    assert bundle != other


def test_preparation_rejects_client_forged_model_even_with_valid_identity():
    bundle, envelope, _, _ = case()
    forged = replace(envelope, model=replace(envelope.model, conclusions=()))
    with pytest.raises(SnapshotContractError):
        api().prepare_local_snapshot(forged, FixedReader(bundle))


def test_reader_failure_has_no_sensitive_exception_context():
    _, envelope, _, _ = case()

    class Reader:
        def read_fixed(self, receipts):
            raise OSError("private-source-path-and-token")

    with pytest.raises(SnapshotContractError) as caught:
        api().prepare_local_snapshot(envelope, Reader())
    assert "private" not in str(caught.value)
    assert caught.value.__context__ is None


def test_valid_job_requires_full_plan_digest_and_exact_ready_receipts():
    _, envelope, job, plan = case()
    context = api().LocalSnapshotWriteContext("job", "owner", 7)
    api().validate_local_snapshot_job(envelope, job, plan, context, GENERATED)


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_token": "other"},
        {"fencing_token": 8},
        {"cancel_requested": True},
        {"state": LocalJobState.UNKNOWN},
        {"stage": LocalStage.BUILDING},
        {"lease_expires_at_utc": GENERATED},
        {"job_id": "foreign"},
        {"units": ()},
        {"actor_ref": "foreign"},
    ],
)
def test_wrong_job_authority_denied(changes):
    _, envelope, job, plan = case()
    with pytest.raises((SnapshotContractError, api().LocalRepositoryError)):
        api().validate_local_snapshot_job(
            envelope,
            replace(job, **changes),
            plan,
            api().LocalSnapshotWriteContext("job", "owner", 7),
            GENERATED,
        )


def test_plan_full_digest_not_core_request_digest_is_required():
    _, envelope, job, plan = case()
    with pytest.raises(SnapshotContractError):
        api().validate_local_snapshot_job(
            envelope,
            job,
            replace(plan, request_sha256="b" * 64),
            api().LocalSnapshotWriteContext("job", "owner", 7),
            GENERATED,
        )


def test_ready_receipt_member_binding_cannot_be_substituted():
    _, envelope, job, plan = case()
    unit = job.units[0]
    wrong = replace(unit.input_receipt, member_sha256="b" * 64)
    job = replace(job, units=(replace(unit, input_receipt=wrong), *job.units[1:]))
    with pytest.raises(SnapshotContractError):
        api().validate_local_snapshot_job(
            envelope,
            job,
            plan,
            api().LocalSnapshotWriteContext("job", "owner", 7),
            GENERATED,
        )


@pytest.mark.parametrize(
    "values", [("", "owner", 7), ("job", "", 7), ("job", "owner", True), ("job", "owner", 0)]
)
def test_context_rejects_empty_or_unfenced_authority(values):
    with pytest.raises(SnapshotContractError):
        api().LocalSnapshotWriteContext(*values)


def artifacts():
    return importlib.import_module("cardbi.local_validation.report_artifacts")


def test_receipt_proof_roundtrip_retains_historical_revision_without_owner_token():
    from cardbi.local_validation.contracts import LocalPublicationReceipt

    _, envelope, _, _ = case()
    receipt = LocalPublicationReceipt(
        "a" * 64,
        envelope.snapshot_id,
        envelope.model.request.report_id,
        13,
        "b" * 64,
        GENERATED,
    )
    proof = artifacts().LocalPublicationProof(
        receipt,
        "job",
        local_report_request_sha256(envelope.request),
        "c" * 64,
    )
    encoded = artifacts().publication_proof_to_json(proof)
    assert b"cardbi.local-publication-receipt.v1" in encoded
    assert b"owner_token" not in encoded
    assert artifacts().publication_proof_from_json(encoded) == proof
    assert artifacts().publication_proof_from_json(encoded).receipt.revision == 13


@pytest.mark.parametrize(
    "value", [b"{}", b'{"version":"foreign"}', b'{"version":1,"version":2}', b"NaN"]
)
def test_receipt_proof_rejects_partial_foreign_or_ambiguous_wire(value):
    with pytest.raises(SnapshotContractError):
        artifacts().publication_proof_from_json(value)


@pytest.mark.parametrize(
    "change",
    [
        {"object_key": "../escape"},
        {"object_key": "C:/private/file"},
        {"kind": "arbitrary"},
        {"size_bytes": True},
        {"content_sha256": "bad"},
        {"expires_at_utc": COMMITTED},
    ],
)
def test_artifact_metadata_is_closed_bounded_and_not_a_client_path(change):
    values = dict(
        artifact_id="a" * 64,
        kind="report-html",
        owner_ref="synthetic-admin",
        snapshot_id="b" * 64,
        object_key="server-key-a",
        content_sha256="c" * 64,
        size_bytes=10,
        created_at_utc=GENERATED,
        expires_at_utc=GENERATED + timedelta(hours=1),
    )
    with pytest.raises(SnapshotContractError):
        artifacts().LocalReportArtifactMetadata(**(values | change))


def test_held_artifact_checks_actual_bytes_and_expiry_not_only_metadata():
    payload = b"complete-html"
    metadata = artifacts().LocalReportArtifactMetadata(
        "a" * 64,
        "report-html",
        "synthetic-admin",
        "b" * 64,
        "server-key-a",
        sha256(payload).hexdigest(),
        len(payload),
        GENERATED,
        GENERATED + timedelta(hours=1),
    )

    class Held:
        def __init__(self):
            self.metadata = metadata
            self.data = payload

        def assert_identity(self):
            pass

        def read_bytes(self, maximum_bytes):
            return self.data

    held = Held()
    assert artifacts().read_held_report_artifact(held, metadata, GENERATED) == payload
    held.data = b"changed-content"
    with pytest.raises(SnapshotContractError):
        artifacts().read_held_report_artifact(held, metadata, GENERATED)
    with pytest.raises(SnapshotContractError):
        artifacts().read_held_report_artifact(held, metadata, metadata.expires_at_utc)


def test_repository_requires_real_injected_artifact_capability_before_any_io():
    from types import SimpleNamespace

    engine = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))
    bundle, _, _, _ = case()
    with pytest.raises(SnapshotContractError):
        api().MySqlLocalSnapshotRepository(engine, FixedReader(bundle), None)


@pytest.mark.parametrize("revision", [True, -1, 1.5, "1", 2**64 - 1])
def test_invalid_cas_revision_denied_before_any_connection(revision):
    from types import SimpleNamespace

    connections = []

    def connect():
        connections.append(True)
        raise AssertionError("connection forbidden")

    engine = SimpleNamespace(dialect=SimpleNamespace(name="mysql"), connect=connect)
    bundle, envelope, _, _ = case()

    class Store:
        def stage(self, **kwargs):
            raise AssertionError("must not stage")

        def hold(self, metadata):
            raise AssertionError("must not hold")

    repository = api().MySqlLocalSnapshotRepository(
        engine,
        FixedReader(bundle),
        Store(),
        context=api().LocalSnapshotWriteContext("job", "owner", 7),
        clock=lambda: GENERATED,
    )
    with pytest.raises(SnapshotContractError):
        repository.publish(envelope, revision)
    assert connections == []


def test_read_only_repository_cannot_publish_without_bound_worker_capability():
    from types import SimpleNamespace

    bundle, envelope, _, _ = case()
    engine = SimpleNamespace(dialect=SimpleNamespace(name="mysql"))

    class Store:
        def stage(self, **kwargs):
            raise AssertionError("must not stage")

        def hold(self, metadata):
            raise AssertionError("must not hold")

    repository = api().MySqlLocalSnapshotRepository(engine, FixedReader(bundle), Store())
    with pytest.raises(api().LocalRepositoryError):
        repository.publish(envelope, 0)


def test_member_association_digest_covers_receipt_member_and_full_dependencies():
    _, envelope, _, _ = case()
    digest = api()._members_sha(envelope)
    assert len(digest) == 64
    receipt = envelope.provenance.receipts[0]
    changed = replace(
        envelope,
        provenance=replace(
            envelope.provenance,
            receipts=(replace(receipt, member_sha256="f" * 64), *envelope.provenance.receipts[1:]),
        ),
    )
    assert api()._members_sha(changed) != digest


class SyntheticArtifactStore:
    """Explicitly non-durable test double; NEVER a protected runtime provider."""

    def __init__(self):
        self.objects = {}
        self.active = 0
        self.fail_kind = None

    @contextmanager
    def hold(self, metadata):
        original = self.objects[metadata.artifact_id]
        assert original[0] == metadata
        store = self

        class Held:
            def __init__(self):
                self.metadata = metadata

            def assert_identity(self):
                if store.objects.get(metadata.artifact_id) != original:
                    raise OSError("synthetic-artifact-replaced")

            def read_bytes(self, maximum_bytes):
                self.assert_identity()
                data = original[1]
                if len(data) > maximum_bytes:
                    raise OSError("synthetic-artifact-over-limit")
                return data

        self.active += 1
        try:
            yield Held()
            Held().assert_identity()
        finally:
            self.active -= 1

    @contextmanager
    def stage(self, *, artifact_id, kind, snapshot_id, owner_ref, content, created_at_utc):
        if kind == self.fail_kind:
            raise OSError("synthetic-stage-fault")
        metadata = artifacts().LocalReportArtifactMetadata(
            artifact_id,
            kind,
            owner_ref,
            snapshot_id,
            artifact_id,
            sha256(content).hexdigest(),
            len(content),
            created_at_utc,
            created_at_utc + timedelta(days=30),
        )
        if artifact_id in self.objects:
            previous, payload = self.objects[artifact_id]
            assert payload == content
            metadata = previous
        else:
            self.objects[artifact_id] = metadata, content
        with self.hold(metadata) as held:
            yield held


@pytest.mark.parametrize("bad", ["stale", "older", "cancel", "fence", "missing"])
def test_cas_negative_boundaries_emit_no_pointer_or_receipt_dml(monkeypatch, bad):
    """Exercise actual CAS branch; replace only external DB reads/transaction IO."""
    from types import SimpleNamespace
    from cardbi.local_validation.contracts import LocalPublicationReceipt

    bundle, envelope, job, plan = case()
    prepared = api().prepare_local_snapshot(envelope, FixedReader(bundle))
    context = api().LocalSnapshotWriteContext("job", "owner", 7)
    repository = api().MySqlLocalSnapshotRepository(
        SimpleNamespace(dialect=SimpleNamespace(name="mysql")),
        FixedReader(bundle),
        SyntheticArtifactStore(),
        context=context,
        clock=lambda: GENERATED,
    )
    receipt = LocalPublicationReceipt(
        "a" * 64,
        envelope.snapshot_id,
        envelope.model.request.report_id,
        2,
        prepared.content_sha256,
        GENERATED,
    )
    metadata = artifacts().LocalReportArtifactMetadata(
        "a" * 64,
        "publication-receipt",
        job.actor_ref,
        envelope.snapshot_id,
        "server-proof",
        "b" * 64,
        10,
        GENERATED,
        GENERATED + timedelta(hours=1),
    )
    html = replace(metadata, artifact_id="c" * 64, kind="report-html", object_key="server-html")
    header = dict(
        snapshot_id=envelope.snapshot_id,
        job_id=job.job_id,
        report_id=envelope.model.request.report_id,
        mode="local_nonformal",
        contract_version=envelope.contract_version,
        request_sha256=local_report_request_sha256(envelope.request),
        content_sha256=prepared.content_sha256,
        state="frozen",
        created_at_utc=GENERATED,
        frozen_at_utc=GENERATED,
        publication_receipt_id=None,
        published_at_utc=None,
    )
    pointer = dict(
        snapshot_id="old",
        revision=0 if bad == "stale" else 1,
        publication_receipt_id="old-receipt",
        published_at_utc=COMMITTED,
    )
    old = dict(
        publication_receipt_id="old-receipt", published_at_utc=COMMITTED, created_at_utc=GENERATED
    )
    dml = []

    class Connection:
        def execute(self, statement):
            if statement.is_select:
                return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: pointer))
            dml.append(statement)
            return SimpleNamespace(rowcount=1)

    connection = Connection()
    monkeypatch.setattr(
        repository._ledger, "_write", lambda operation, recover: operation(connection)
    )
    monkeypatch.setattr(
        repository,
        "_row",
        lambda conn, sid, **kwargs: (
            None if bad == "missing" else (header if sid == envelope.snapshot_id else old)
        ),
    )
    monkeypatch.setattr(repository, "_check_inputs", lambda *args: None)

    def fresh_job(*args, **kwargs):
        changed = replace(job, cancel_requested=True) if bad == "cancel" else job
        if bad == "fence":
            changed = replace(job, fencing_token=8)
        api().validate_local_snapshot_job(envelope, changed, plan, context, GENERATED)
        return changed

    monkeypatch.setattr(repository, "_job", fresh_job)
    with pytest.raises((SnapshotContractError, api().LocalRepositoryError)):
        repository._cas(prepared, 1, receipt, metadata, html)
    assert dml == []


def test_provider_runtime_error_cannot_leak_from_repository_boundary(monkeypatch):
    from types import SimpleNamespace

    bundle, envelope, _, _ = case()
    repository = api().MySqlLocalSnapshotRepository(
        SimpleNamespace(dialect=SimpleNamespace(name="mysql")),
        FixedReader(bundle),
        SyntheticArtifactStore(),
    )

    def fault(*args):
        raise RuntimeError("private-artifact-path-and-credentials")

    monkeypatch.setattr(repository, "_publish", fault)
    with pytest.raises(SnapshotContractError) as caught:
        repository.publish(envelope, 0)
    assert caught.value.__context__ is None
    assert "private" not in str(caught.value)


@pytest.mark.parametrize(
    "bad", ["job", "request", "members", "model-hash", "owner", "expired", "unpublished"]
)
def test_frozen_receipt_proof_cannot_authorize_another_binding(bad):
    from types import SimpleNamespace
    from cardbi.local_validation.contracts import LocalPublicationReceipt

    bundle, envelope, job, _ = case()
    prepared = api().prepare_local_snapshot(envelope, FixedReader(bundle))
    store = SyntheticArtifactStore()
    repository = api().MySqlLocalSnapshotRepository(
        SimpleNamespace(dialect=SimpleNamespace(name="mysql")),
        FixedReader(bundle),
        store,
        clock=lambda: GENERATED,
    )
    receipt = LocalPublicationReceipt(
        "a" * 64,
        envelope.snapshot_id,
        envelope.model.request.report_id,
        3,
        prepared.content_sha256,
        GENERATED,
    )
    if bad == "model-hash":
        receipt = replace(receipt, content_sha256="f" * 64)
    proof = artifacts().LocalPublicationProof(
        receipt,
        "foreign-job" if bad == "job" else job.job_id,
        "f" * 64 if bad == "request" else local_report_request_sha256(envelope.request),
        "f" * 64 if bad == "members" else api()._members_sha(envelope),
    )
    with store.stage(
        artifact_id="b" * 64,
        kind="report-html",
        snapshot_id=envelope.snapshot_id,
        owner_ref=job.actor_ref,
        content=prepared.html,
        created_at_utc=GENERATED,
    ) as held:
        html_metadata = held.metadata
    with store.stage(
        artifact_id="a" * 64,
        kind="publication-receipt",
        snapshot_id=envelope.snapshot_id,
        owner_ref="foreign" if bad == "owner" else job.actor_ref,
        content=artifacts().publication_proof_to_json(proof),
        created_at_utc=GENERATED,
    ) as held:
        proof_metadata = held.metadata
    if bad == "expired":
        repository.clock = lambda: GENERATED + timedelta(days=30)
    frozen = api()._Frozen(
        envelope,
        job.job_id,
        prepared.content_sha256,
        html_metadata,
        None if bad == "unpublished" else proof_metadata,
        None if bad == "unpublished" else GENERATED,
    )
    with pytest.raises(SnapshotContractError):
        repository._published(frozen, job.actor_ref)


@pytest.mark.parametrize(
    "bad", [None, "content", "member", "dependency", "partial", "future", "chronology"]
)
def test_frozen_sql_payload_is_strictly_reconciled_without_files_or_source(bad):
    from types import SimpleNamespace
    import json
    from dataclasses import asdict

    bundle, envelope, job, _ = case()
    prepared = api().prepare_local_snapshot(envelope, FixedReader(bundle))
    store = SyntheticArtifactStore()
    repository = api().MySqlLocalSnapshotRepository(
        SimpleNamespace(dialect=SimpleNamespace(name="mysql")),
        FixedReader(bundle),
        store,
        clock=lambda: GENERATED,
    )
    header = dict(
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
        publication_receipt_id=None,
        published_at_utc=None,
    )
    inputs = [
        dict(
            snapshot_id=envelope.snapshot_id,
            input_version_id=item.input_version_id,
            member_sha256=item.member_sha256,
            dependencies_sha256=item.dependencies_sha256,
            dependencies_json=json.loads(item.dependencies_json),
        )
        for item in prepared.inputs
    ]
    metadata = artifacts().LocalReportArtifactMetadata(
        "b" * 64,
        "report-html",
        job.actor_ref,
        envelope.snapshot_id,
        "server-html",
        prepared.html_sha256,
        len(prepared.html),
        GENERATED,
        GENERATED + timedelta(days=30),
    )
    if bad == "content":
        header["content_sha256"] = "f" * 64
    if bad == "member":
        inputs[0]["member_sha256"] = "f" * 64
    if bad == "dependency":
        inputs[0]["dependencies_json"] = []
    if bad == "partial":
        inputs.pop()
    if bad == "future":
        header["frozen_at_utc"] = GENERATED + timedelta(hours=1)
    if bad == "chronology":
        header["frozen_at_utc"] = COMMITTED
    rows = dict(
        local_report_snapshot=[header],
        local_snapshot_input=inputs,
        local_artifact=[asdict(metadata) | {"attempt_id": None}],
    )

    class Connection:
        def execute(self, statement):
            assert statement.is_select
            selected = rows[statement.get_final_froms()[0].name]
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(
                    first=lambda: selected[0] if selected else None, all=lambda: selected
                )
            )

    if bad is None:
        assert repository._load(Connection(), envelope.snapshot_id).envelope == envelope
    else:
        with pytest.raises(SnapshotContractError):
            repository._load(Connection(), envelope.snapshot_id)
    assert store.objects == {}  # SQL model validation does not touch artifact files.


def test_pointer_cas_header_query_does_not_fetch_full_model_json():
    from types import SimpleNamespace

    bundle, envelope, _, _ = case()
    repository = api().MySqlLocalSnapshotRepository(
        SimpleNamespace(dialect=SimpleNamespace(name="mysql")),
        FixedReader(bundle),
        SyntheticArtifactStore(),
    )
    statements = []

    class Connection:
        def execute(self, statement):
            statements.append(statement)
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: None))

    assert repository._row(Connection(), envelope.snapshot_id, header_only=True) is None
    assert "model_json" not in statements[0].selected_columns.keys()
    assert "content_sha256" in statements[0].selected_columns.keys()


@pytest.mark.parametrize("observed_currency", [False, True])
def test_snapshot_sql_zero_fixture_respects_comparison_evidence(observed_currency):
    """Run the actual SQL fixture's request through real pure report transforms."""
    from tests.integration.local_validation.test_snapshots import _snapshot_spec

    request = _snapshot_spec(comparison=True, observed_currency=observed_currency)
    days = tuple(sorted({key.business_date.day for key in request.launch_keys}))
    bundle, receipts = fixture(days=days, empty=not observed_currency)
    envelope = builder(bundle).build(receipts, request)
    assert envelope.model.coverage.current_complete
    assert envelope.model.coverage.comparison_complete is observed_currency
    assert envelope.model.coverage.continuous
    assert request.filters.currencies == (("USD",) if observed_currency else ())
    assert len(envelope.model.coverage.cells) == 8
    assert "TIMEZONE_UNCONFIRMED" in envelope.model.coverage.reason_codes
    assert envelope.provenance.qualification_proven is False


def test_explicit_currency_cannot_be_invented_from_all_zero_comparison_inputs():
    from tests.integration.local_validation.test_snapshots import _snapshot_spec

    bundle, receipts = fixture(days=(15, 16, 17, 18), empty=True)
    with pytest.raises(SnapshotContractError, match="UNKNOWN_DIMENSION"):
        builder(bundle).build(receipts, _snapshot_spec(comparison=True, observed_currency=True))


def test_one_day_comparison_stays_observation_even_with_observed_currency():
    from datetime import date
    from cardbi.contracts.report_input import DateWindow
    from cardbi.local_validation.contracts import LocalReportSpec
    from tests.helpers.local_validation import filters

    bundle, receipts = fixture(days=(17, 18))
    current = DateWindow(date(2026, 10, 18), date(2026, 10, 18))
    previous = DateWindow(date(2026, 10, 17), date(2026, 10, 17))
    selected = replace(filters(current), currencies=("USD",))
    envelope = builder(bundle).build(
        receipts, LocalReportSpec(current, previous, selected.institution_ids, selected)
    )
    assert envelope.model.coverage.current_complete
    assert not envelope.model.coverage.continuous
    assert not envelope.model.coverage.comparison_complete
    assert "OBSERVATION_INCOMPLETE" in envelope.model.coverage.reason_codes
    assert envelope.provenance.qualification_proven is False
