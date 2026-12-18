import hashlib
import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

import cardbi.connector.smartbi.package as package_module
from cardbi.connector.models import ExtractionRequest
from cardbi.connector.smartbi.encoding import canonicalize_gb18030_csv
from cardbi.connector.smartbi.package import (
    PackageError,
    PackageErrorCode,
    RawPackagePublisher,
    HistoricalRawPackagePublisher,
    SafeExtractorMetadata,
)
from cardbi.connector.smartbi.ledger import LeaseLostError
from cardbi.connector.smartbi.service import _AttemptFailure
from cardbi.connector.smartbi.result import SmartBiCliResult, SmartBiToolHealth
from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS
from cardbi.ingestion.raw_verifier import RawPackageVerificationError, verify_raw_package
from cardbi.connector.smartbi.encoding import canonicalize_smartbi_csv
from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile
from cardbi.connector.smartbi.native_result import NormalizedExtractionResult

RESOURCE_ID = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"
NOW = datetime(2026, 8, 1, 1, tzinfo=UTC)


def _v2_inputs(tmp_path: Path, encoding: str = "utf-8"):
    request, old, metadata, evidence = _inputs(tmp_path)
    evidence.close()
    source = tmp_path / "native.csv"
    source_bytes = _source_bytes().decode("gb18030").encode(encoding)
    source.write_bytes(source_bytes)
    evidence = canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "v2-private"
    )
    profile = SmartBiCliCapabilityProfile(
        1,
        "smartbi-native-query-v1",
        "business-view-query-v1",
        "native-ok-data-meta-v1",
        "explicit-limit-zero-v1",
        "exact-card-order2-header-detect-v1",
        "cli-existing-encrypted-profile-v1",
    )
    artifact = SmartBiArtifactEvidence("b" * 64, "future 99.7", profile.profile_id, profile.sha256)
    outcome = NormalizedExtractionResult(
        request.batch_identity,
        1,
        1,
        artifact,
        old.health.tool_expires_at,
        old.health.credential_expires_at,
    )
    return (
        request,
        outcome,
        replace(metadata, source_encoding=encoding),
        evidence,
        artifact,
        profile,
        source_bytes,
    )


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_v2_publish_and_exact_recovery_preserve_original_bytes(
    tmp_path: Path, encoding: str
) -> None:
    request, outcome, metadata, evidence, artifact, profile, source = _v2_inputs(tmp_path, encoding)
    publisher = _publisher(tmp_path)
    # The new producer is always the public RawPackagePublisher, never the historical route.
    publisher = RawPackagePublisher(
        staging_root=tmp_path / "staging", raw_root=tmp_path / "raw", max_data_bytes=10_000_000
    )
    try:
        published = publisher.publish(
            request, outcome, evidence, metadata, artifact=artifact, capability=profile
        )
        root = tmp_path / "raw" / published.relative_directory
        before = {p.name: p.read_bytes() for p in root.iterdir()}
        assert published.source_evidence.schema_version == 2
        assert published.source_evidence.encoding == encoding
        assert published.source_evidence.executable_sha256 == artifact.executable_sha256
        assert (root / "source-export.csv").read_bytes() == source
        assert verify_raw_package(root, 1, 10_000_000).manifest.contract_version == 1
        assert (
            publisher.recover(
                request, outcome, evidence, metadata, artifact=artifact, capability=profile
            )
            == published
        )
        assert {p.name: p.read_bytes() for p in root.iterdir()} == before
        with pytest.raises(PackageError, match="PACKAGE_CONFLICT"):
            publisher.publish(
                request, outcome, evidence, metadata, artifact=artifact, capability=profile
            )
    finally:
        evidence.close()


@pytest.mark.parametrize("mutation", ["artifact", "capability", "encoding", "count", "batch"])
def test_v2_rejects_mismatched_bindings_before_any_effect(tmp_path: Path, mutation: str) -> None:
    request, outcome, metadata, evidence, artifact, profile, _ = _v2_inputs(tmp_path)
    _publisher(tmp_path)
    publisher = RawPackagePublisher(
        staging_root=tmp_path / "staging", raw_root=tmp_path / "raw", max_data_bytes=10_000_000
    )
    if mutation == "artifact":
        artifact = replace(artifact, executable_sha256="c" * 64)
    elif mutation == "capability":
        profile = replace(profile, encoding_contract="unknown")
    elif mutation == "encoding":
        metadata = replace(metadata, source_encoding="gb18030")
    elif mutation == "count":
        outcome = replace(outcome, returned_rows=0, total_rows=0)
    else:
        outcome = replace(
            outcome, batch_identity=replace(request.batch_identity, institution_id="other")
        )
    try:
        with pytest.raises(PackageError, match="INVALID_INPUT"):
            publisher.publish(
                request, outcome, evidence, metadata, artifact=artifact, capability=profile
            )
        assert not list((tmp_path / "raw").iterdir())
        assert not list((tmp_path / "staging").iterdir())
    finally:
        evidence.close()


@pytest.mark.parametrize(
    "mutation",
    [
        "source",
        "digest",
        "encoding",
        "version",
        "profile",
        "executable",
        "downgrade",
        "missing",
        "unknown",
        "canonical",
    ],
)
def test_v2_verifier_rejects_tampered_source_and_downgrade(tmp_path: Path, mutation: str) -> None:
    request, outcome, metadata, evidence, artifact, profile, _ = _v2_inputs(tmp_path)
    _publisher(tmp_path)
    publisher = RawPackagePublisher(
        staging_root=tmp_path / "staging", raw_root=tmp_path / "raw", max_data_bytes=10_000_000
    )
    try:
        published = publisher.publish(
            request, outcome, evidence, metadata, artifact=artifact, capability=profile
        )
        root = tmp_path / "raw" / published.relative_directory
        path = root / "source-evidence.json"
        payload = json.loads(path.read_bytes())
        if mutation == "source":
            (root / "source-export.csv").write_bytes(b"changed")
        elif mutation == "digest":
            (root / "source-export.csv.sha256").write_bytes(b"bad")
        elif mutation == "missing":
            path.unlink()
        elif mutation == "canonical":
            content = (root / "data.csv").read_bytes().replace(b"synthetic", b"different")
            digest = hashlib.sha256(content).hexdigest()
            (root / "data.csv").write_bytes(content)
            manifest = json.loads((root / "manifest.json").read_bytes())
            manifest.update(data_file_size=len(content), data_file_sha256=digest)
            (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (root / "data.csv.sha256").write_bytes(f"{digest}  data.csv\n".encode())
        else:
            if mutation == "encoding":
                payload["encoding"] = "gb18030"
            elif mutation == "version":
                payload["reported_version"] = "other future"
            elif mutation == "profile":
                payload["capability_profile_sha256"] = "d" * 64
            elif mutation == "executable":
                payload["executable_sha256"] = "c" * 64
            elif mutation == "unknown":
                payload["extra"] = 1
            else:
                payload["schema_version"] = 1
            path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(RawPackageVerificationError):
            verify_raw_package(root, 1, 10_000_000)
        with pytest.raises(PackageError, match="PACKAGE_CONFLICT"):
            publisher.recover(
                request, outcome, evidence, metadata, artifact=artifact, capability=profile
            )
    finally:
        evidence.close()


def _source_bytes() -> bytes:
    values = ["synthetic"] * len(CARD_ORDER2_COLUMNS)
    return (",".join(CARD_ORDER2_COLUMNS) + "\r\n" + ",".join(values) + "\r\n").encode("gb18030")


def test_normalized_result_cannot_use_historical_publish_or_recover(tmp_path: Path) -> None:
    request, outcome, metadata, evidence, artifact, profile, _ = _v2_inputs(tmp_path, "gb18030")
    historical = _publisher(tmp_path)
    try:
        for operation in (historical.publish, historical.recover):
            with pytest.raises(PackageError, match="INVALID_INPUT"):
                operation(request, outcome, evidence, metadata)
        producer = RawPackagePublisher(
            staging_root=tmp_path / "staging", raw_root=tmp_path / "raw", max_data_bytes=10_000_000
        )
        legacy = SmartBiCliResult(
            outcome.batch_identity,
            1,
            1,
            SmartBiToolHealth(
                "smartbiaic", "future 99.7", outcome.tool_expires_at, outcome.credential_expires_at
            ),
        )
        with pytest.raises(PackageError, match="INVALID_INPUT"):
            producer.publish(
                request, legacy, evidence, metadata, artifact=artifact, capability=profile
            )
        assert not list((tmp_path / "raw").iterdir())
    finally:
        evidence.close()


def test_v2_cannot_be_relabelled_as_valid_historical_sidecar(tmp_path: Path) -> None:
    request, outcome, metadata, evidence, artifact, profile, _ = _v2_inputs(tmp_path, "gb18030")
    _publisher(tmp_path)
    publisher = RawPackagePublisher(
        staging_root=tmp_path / "staging", raw_root=tmp_path / "raw", max_data_bytes=10_000_000
    )
    try:
        package = publisher.publish(
            request, outcome, evidence, metadata, artifact=artifact, capability=profile
        )
        root = tmp_path / "raw" / package.relative_directory
        payload = json.loads((root / "source-evidence.json").read_bytes())
        historical = {
            key: payload[key]
            for key in ("file", "digest_file", "encoding", "file_size", "sha256", "retention")
        }
        historical["schema_version"] = 1
        (root / "source-evidence.json").write_text(json.dumps(historical), encoding="utf-8")
        with pytest.raises(RawPackageVerificationError):
            verify_raw_package(root, 1, 10_000_000)
        with pytest.raises(PackageError, match="PACKAGE_CONFLICT"):
            publisher.recover(
                request, outcome, evidence, metadata, artifact=artifact, capability=profile
            )
    finally:
        evidence.close()


def _inputs(tmp_path: Path, *, run_id: str = "run-0001", institution: str = "inst-001"):
    identity = BatchIdentity(RESOURCE_ID, institution, date(2026, 8, 1))
    request = ExtractionRequest(
        identity,
        run_id,
        1,
        {
            "source_alias": "card_order2.v1",
            "institution_id": institution,
            "start_date": "2026-08-01",
            "end_date": "2026-08-01",
        },
    )
    outcome = SmartBiCliResult(
        identity,
        1,
        1,
        SmartBiToolHealth("smartbiaic", "1.0.0", NOW + timedelta(days=2), NOW + timedelta(days=1)),
    )
    metadata = SafeExtractorMetadata(
        source_name="card-order-2",
        extractor_type="managed-smartbi-cli",
        extractor_version="2.0.0",
        source_node_id="node-01",
        classification="sensitive",
        source_encoding="gb18030",
        started_at=NOW,
        finished_at=NOW + timedelta(minutes=1),
        actual_source_attempts=2,
    )
    source = tmp_path / "input.csv"
    source.write_bytes(_source_bytes())
    private = tmp_path / "private"
    evidence = canonicalize_gb18030_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=private
    )
    return request, outcome, metadata, evidence


def _publisher(tmp_path: Path) -> HistoricalRawPackagePublisher:
    staging = tmp_path / "staging"
    raw = tmp_path / "raw"
    staging.mkdir()
    raw.mkdir()
    return HistoricalRawPackagePublisher(
        staging_root=staging, raw_root=raw, max_data_bytes=10_000_000
    )


def test_publish_builds_verified_immutable_package_with_complete_last(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    events: list[str] = []
    publisher._event_hook = events.append

    try:
        published = publisher.publish(request, outcome, evidence, metadata)
    finally:
        evidence.close()

    root = tmp_path / "raw" / Path(published.relative_directory)
    assert published.relative_directory == "card_order2.v1/inst-001/2026-08-01/run-0001"
    assert sorted(path.name for path in root.iterdir()) == [
        "COMPLETE",
        "cli-result.json",
        "data.csv",
        "data.csv.sha256",
        "manifest.json",
        "producer-result.json",
        "producer-result.json.sha256",
        "source-evidence.json",
        "source-export.csv",
        "source-export.csv.sha256",
    ]
    assert events[-3:] == ["candidate_verified", "complete_flushed", "published"]
    verified = verify_raw_package(root, expected_version=1, max_bytes=10_000_000)
    assert verified.parsed_row_count == outcome.row_count
    assert published.manifest == verified.manifest
    assert published.source_evidence.sha256 == hashlib.sha256(_source_bytes()).hexdigest()

    sidecar = json.loads((root / "source-evidence.json").read_text(encoding="utf-8"))
    assert sidecar == published.source_evidence.model_dump(mode="json")
    assert sidecar["schema_version"] == 1
    assert sidecar["encoding"] == "gb18030"
    assert str(tmp_path) not in json.dumps(sidecar)
    producer_bytes = (root / "producer-result.json").read_bytes()
    producer = json.loads(producer_bytes)
    assert producer == {
        "actualSourceAttemptCount": 2,
        "query": {
            "businessDate": "2026-08-01",
            "endDate": "2026-08-01",
            "institutionId": "inst-001",
            "sourceAlias": "card_order2.v1",
            "sourceResourceId": RESOURCE_ID,
            "startDate": "2026-08-01",
            "toolVersion": "1.0.0",
            "toolExpiresAt": "2026-08-03T01:00:00Z",
            "credentialExpiresAt": "2026-08-02T01:00:00Z",
        },
        "result": {
            "batch": {
                "businessDate": "2026-08-01",
                "institutionId": "inst-001",
                "sourceResourceId": RESOURCE_ID,
            },
            "credential": {"expiresAt": "2026-08-02T01:00:00Z"},
            "rows": {"rowCount": 1, "totalRows": 1},
            "schemaVersion": "cardbi.smartbi-cli-result.v1",
            "status": "success",
            "tool": {
                "expiresAt": "2026-08-03T01:00:00Z",
                "name": "smartbiaic",
                "version": "1.0.0",
            },
        },
        "schemaVersion": "cardbi.smartbi-producer-result.v1",
    }
    assert (root / "producer-result.json.sha256").read_text(encoding="ascii") == (
        f"{hashlib.sha256(producer_bytes).hexdigest()}  producer-result.json\n"
    )
    assert json.loads((root / "cli-result.json").read_text(encoding="utf-8")) == producer["result"]
    assert not list((tmp_path / "staging").rglob("*.partial"))


@pytest.mark.parametrize("mutation", ["omit", "mismatch"])
def test_raw_verifier_and_recovery_reject_missing_or_mismatched_producer_evidence(
    tmp_path: Path, mutation: str
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    try:
        published = publisher.publish(request, outcome, evidence, metadata)
        root = tmp_path / "raw" / Path(published.relative_directory)
        if mutation == "omit":
            (root / "producer-result.json.sha256").unlink()
        else:
            payload = json.loads((root / "producer-result.json").read_text(encoding="utf-8"))
            payload["query"]["endDate"] = "2026-08-02"
            (root / "producer-result.json").write_text(
                json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                + "\n",
                encoding="utf-8",
            )

        with pytest.raises(RawPackageVerificationError):
            verify_raw_package(root, expected_version=1, max_bytes=10_000_000)
        with pytest.raises(PackageError, match="PACKAGE_CONFLICT"):
            publisher.recover(request, outcome, evidence, metadata)
    finally:
        evidence.close()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda result: result.pop("credential"),
        lambda result: result["batch"].__setitem__("institutionId", "other"),
        lambda result: result["rows"].__setitem__("rowCount", 0),
        lambda result: result.__setitem__("status", "zero_rows"),
        lambda result: result["tool"].__setitem__("version", "9.9.9"),
        lambda result: result["tool"].__setitem__("expiresAt", "2026-08-04T01:00:00Z"),
        lambda result: result["credential"].__setitem__("expiresAt", "2026-08-04T01:00:00Z"),
    ],
)
def test_rehashed_malformed_or_inconsistent_nested_result_is_rejected_for_recovery(
    tmp_path: Path, mutate: object
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    try:
        published = publisher.publish(request, outcome, evidence, metadata)
        root = tmp_path / "raw" / Path(published.relative_directory)
        producer_path = root / "producer-result.json"
        payload = json.loads(producer_path.read_text(encoding="utf-8"))
        mutate(payload["result"])  # type: ignore[operator]
        encoded = (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        producer_path.write_bytes(encoded)
        (root / "cli-result.json").write_bytes(
            (json.dumps(payload["result"], sort_keys=True, separators=(",", ":")) + "\n").encode()
        )
        (root / "producer-result.json.sha256").write_text(
            f"{hashlib.sha256(encoded).hexdigest()}  producer-result.json\n", encoding="ascii"
        )

        with pytest.raises(RawPackageVerificationError):
            verify_raw_package(root, expected_version=1, max_bytes=10_000_000)
        with pytest.raises(PackageError, match="PACKAGE_CONFLICT"):
            publisher.recover(request, outcome, evidence, metadata)
    finally:
        evidence.close()


def test_candidate_is_reserved_before_mkdir_and_bound_after_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    events: list[str] = []
    original_open = package_module._open_held_directory

    def observe_open(path: Path, *args: object, **kwargs: object):
        if path.name == "run-0001.partial":
            events.append("open")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(package_module, "_open_held_directory", observe_open)
    try:
        publisher.publish(
            request,
            outcome,
            evidence,
            metadata,
            candidate_reserver=lambda name: events.append(f"reserve:{name}"),
            publication_guard=lambda effect: events.append(f"guard:{effect.value}"),
            candidate_observer=lambda _identity: events.append("bind"),
        )
    finally:
        evidence.close()

    assert events[:4] == [
        "reserve:run-0001.partial",
        "guard:candidate_create",
        "open",
        "bind",
    ]


def test_pre_mkdir_crash_keeps_reservation_without_materialized_candidate(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    reservations: list[str] = []

    def crash(_effect: object) -> None:
        raise KeyboardInterrupt

    try:
        with pytest.raises(KeyboardInterrupt):
            publisher.publish(
                request,
                outcome,
                evidence,
                metadata,
                candidate_reserver=reservations.append,
                publication_guard=crash,
            )
    finally:
        evidence.close()

    assert reservations == ["run-0001.partial"]
    assert not list((tmp_path / "staging").rglob("*.partial"))


def test_post_mkdir_pre_open_crash_keeps_reservation_and_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    reservations: list[str] = []
    original_open = package_module._open_held_directory

    def crash_on_candidate(path: Path, *args: object, **kwargs: object):
        if path.name == "run-0001.partial":
            raise KeyboardInterrupt
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(package_module, "_open_held_directory", crash_on_candidate)
    try:
        with pytest.raises(KeyboardInterrupt):
            publisher.publish(
                request,
                outcome,
                evidence,
                metadata,
                candidate_reserver=reservations.append,
            )
    finally:
        evidence.close()

    assert reservations == ["run-0001.partial"]
    assert len(list((tmp_path / "staging").rglob("run-0001.partial"))) == 1


def test_post_open_observer_crash_surfaces_exact_bound_identity(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)

    def crash(_identity: object) -> None:
        raise KeyboardInterrupt

    try:
        with pytest.raises(PackageError) as caught:
            publisher.publish(
                request,
                outcome,
                evidence,
                metadata,
                candidate_reserver=lambda _name: None,
                candidate_observer=crash,
            )
    finally:
        evidence.close()

    partial = next((tmp_path / "staging").rglob("run-0001.partial"))
    assert caught.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
    assert caught.value.orphan is not None
    assert caught.value.orphan.candidate_name == partial.name
    assert caught.value.orphan.object_id == partial.stat().st_ino


def test_preflight_reserves_and_opens_existing_candidate_without_modifying_it(
    tmp_path: Path,
) -> None:
    request, _outcome, _metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    candidate = (
        tmp_path / "staging" / "card_order2.v1" / "inst-001" / "2026-08-01" / "run-0001.partial"
    )
    candidate.mkdir(parents=True)
    marker = candidate / "preserve"
    marker.write_bytes(b"retained")
    reservations: list[str] = []
    try:
        identity = publisher.inspect_candidate(request, candidate_reserver=reservations.append)
    finally:
        evidence.close()

    assert reservations == ["run-0001.partial"]
    assert identity is not None
    assert identity.candidate_name == candidate.name
    assert identity.object_id == candidate.stat().st_ino
    assert marker.read_bytes() == b"retained"


def test_preflight_absent_candidate_has_no_reservation(tmp_path: Path) -> None:
    request, _outcome, _metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    try:
        assert publisher.inspect_candidate(request, candidate_reserver=pytest.fail) is None
    finally:
        evidence.close()


def test_preflight_symlink_candidate_reserves_then_fails_closed(
    tmp_path: Path,
) -> None:
    request, _outcome, _metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    parent = tmp_path / "staging" / "card_order2.v1" / "inst-001" / "2026-08-01"
    parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    candidate = parent / "run-0001.partial"
    try:
        candidate.symlink_to(outside, target_is_directory=True)
    except OSError:
        evidence.close()
        pytest.skip("directory symlink creation is unavailable")
    reservations: list[str] = []
    try:
        with pytest.raises(PackageError) as caught:
            publisher.inspect_candidate(request, candidate_reserver=reservations.append)
    finally:
        evidence.close()

    assert reservations == ["run-0001.partial"]
    assert caught.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
    assert candidate.is_symlink()


def test_preflight_identity_open_uncertainty_reserves_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, _outcome, _metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    candidate = (
        tmp_path / "staging" / "card_order2.v1" / "inst-001" / "2026-08-01" / "run-0001.partial"
    )
    candidate.mkdir(parents=True)
    reservations: list[str] = []
    monkeypatch.setattr(
        package_module,
        "_open_held_child_directory",
        lambda *_args: (_ for _ in ()).throw(OSError("identity changed")),
    )
    try:
        with pytest.raises(PackageError) as caught:
            publisher.inspect_candidate(request, candidate_reserver=reservations.append)
    finally:
        evidence.close()

    assert reservations == [candidate.name]
    assert caught.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
    assert candidate.is_dir()


def test_preflight_case_ambiguous_candidate_reserves_and_fails_closed(tmp_path: Path) -> None:
    request, _outcome, _metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    candidate = (
        tmp_path / "staging" / "card_order2.v1" / "inst-001" / "2026-08-01" / "RUN-0001.partial"
    )
    candidate.mkdir(parents=True)
    reservations: list[str] = []
    try:
        with pytest.raises(PackageError) as caught:
            publisher.inspect_candidate(request, candidate_reserver=reservations.append)
    finally:
        evidence.close()

    assert reservations == ["run-0001.partial"]
    assert caught.value.code is PackageErrorCode.UNSAFE_PATH
    assert candidate.is_dir()


def test_publish_reserves_before_reporting_a_late_candidate_collision(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    candidate = (
        tmp_path / "staging" / "card_order2.v1" / "inst-001" / "2026-08-01" / "run-0001.partial"
    )
    candidate.mkdir(parents=True)
    reservations: list[str] = []
    try:
        with pytest.raises(PackageError) as caught:
            publisher.publish(
                request,
                outcome,
                evidence,
                metadata,
                candidate_reserver=reservations.append,
            )
    finally:
        evidence.close()

    assert reservations == [candidate.name]
    assert caught.value.code is PackageErrorCode.PACKAGE_CONFLICT


@pytest.mark.parametrize(
    "blocked_effect",
    [
        "canonical_copy",
        "source_copy",
        "manifest_write",
        "manifest_flush",
        "cli_result_write",
        "cli_result_flush",
        "data_digest_write",
        "data_digest_flush",
        "source_digest_write",
        "source_digest_flush",
        "source_metadata_write",
        "source_metadata_flush",
        "complete_write",
        "complete_flush",
        "candidate_durability",
        "atomic_publish",
        "final_durability",
    ],
)
@pytest.mark.parametrize("guard_failure", ["lease", "cancellation"])
def test_publication_guard_blocks_every_real_package_effect_without_final_package(
    tmp_path: Path, blocked_effect: str, guard_failure: str
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    observed: list[str] = []

    def guard(effect: object) -> None:
        value = str(getattr(effect, "value", effect))
        observed.append(value)
        if value == blocked_effect:
            if guard_failure == "lease":
                raise LeaseLostError()
            raise _AttemptFailure(1, "SMARTBI_CANCELLED", False)

    try:
        with pytest.raises(PackageError) as caught:
            publisher.publish(
                request,
                outcome,
                evidence,
                metadata,
                publication_guard=guard,
            )
    finally:
        evidence.close()

    assert blocked_effect in observed
    assert caught.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
    assert caught.value.orphan is not None
    partial = next((tmp_path / "staging").rglob("run-0001.partial"))
    partial_stat = partial.stat()
    assert caught.value.orphan.volume_id > 0
    assert caught.value.orphan.object_id == partial_stat.st_ino
    if blocked_effect == "final_durability":
        assert caught.value.package_candidate is not None
        assert caught.value.package_candidate.relative_directory.endswith("/run-0001")
        assert caught.value.package_candidate.manifest.data_file_sha256 == evidence.canonical_sha256
    else:
        assert caught.value.package_candidate is None
    assert not (
        tmp_path / "raw" / "card_order2.v1" / "inst-001" / "2026-08-01" / "run-0001"
    ).exists()


def test_candidate_create_guard_failure_leaves_no_object(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)

    def guard(effect: object) -> None:
        if getattr(effect, "value", effect) == "candidate_create":
            raise LeaseLostError()

    try:
        with pytest.raises(LeaseLostError):
            publisher.publish(request, outcome, evidence, metadata, publication_guard=guard)
    finally:
        evidence.close()

    assert not list((tmp_path / "staging").rglob("*.partial"))


def test_successful_post_rename_rollback_syncs_both_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    synced: list[Path] = []
    original_sync = package_module._fsync_directory

    def tracked_sync(path: Path) -> None:
        synced.append(path)
        original_sync(path)

    def guard(effect: object) -> None:
        if getattr(effect, "value", effect) == "final_durability":
            raise LeaseLostError()

    monkeypatch.setattr(package_module, "_fsync_directory", tracked_sync)
    try:
        with pytest.raises(PackageError) as caught:
            publisher.publish(request, outcome, evidence, metadata, publication_guard=guard)
    finally:
        evidence.close()

    assert caught.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
    staging_parent = tmp_path / "staging" / "card_order2.v1" / "inst-001" / "2026-08-01"
    final_parent = tmp_path / "raw" / "card_order2.v1" / "inst-001" / "2026-08-01"
    assert synced[-2:] == [final_parent, staging_parent]


def test_exact_package_recovery_is_idempotent_and_mismatch_conflicts(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    try:
        first = publisher.publish(request, outcome, evidence, metadata)
        with pytest.raises(PackageError) as collision:
            publisher.publish(request, outcome, evidence, metadata)
        assert collision.value.code is PackageErrorCode.PACKAGE_CONFLICT

        second = publisher.recover(request, outcome, evidence, metadata)
        assert second == first

        package_root = tmp_path / "raw" / Path(first.relative_directory)
        (package_root / "source-evidence.json").write_text("{}", encoding="utf-8")
        with pytest.raises(PackageError) as exc_info:
            publisher.recover(request, outcome, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.PACKAGE_CONFLICT
    finally:
        evidence.close()


def test_post_publish_uncertainty_preserves_replacement_and_reports_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    final = tmp_path / "raw" / "card_order2.v1" / "inst-001" / "2026-08-01" / "run-0001"
    replacement = final.parent / "replacement"
    original_sync = package_module._fsync_directory

    def replace_after_commit(path: Path) -> None:
        if path == final.parent and final.exists():
            final.replace(final.parent / "displaced")
            replacement.mkdir()
            (replacement / "unrelated").write_bytes(b"keep")
            replacement.replace(final)
            raise OSError("injected uncertain directory sync")
        original_sync(path)

    monkeypatch.setattr(package_module, "_fsync_directory", replace_after_commit)
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, outcome, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
        assert (final / "unrelated").read_bytes() == b"keep"
        assert (final.parent / "displaced" / "COMPLETE").exists()
    finally:
        evidence.close()


def test_atomic_move_then_error_is_indeterminate_and_preserves_visible_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    original_publish = package_module._publish_directory_no_replace

    def commit_then_error(*args: object) -> None:
        original_publish(*args)  # type: ignore[arg-type]
        raise OSError("injected unknown move outcome")

    monkeypatch.setattr(package_module, "_publish_directory_no_replace", commit_then_error)
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, outcome, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
        assert exc_info.value.package_candidate is not None
        assert exc_info.value.package_candidate.relative_directory.endswith("/run-0001")
        assert (
            exc_info.value.package_candidate.manifest.data_file_sha256 == evidence.canonical_sha256
        )
        final = tmp_path / "raw" / "card_order2.v1" / "inst-001" / "2026-08-01" / "run-0001"
        assert (final / "COMPLETE").exists()
    finally:
        evidence.close()


def test_atomic_move_then_disappear_is_always_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    original_publish = package_module._publish_directory_no_replace
    displaced = tmp_path / "committed-but-renamed"

    def commit_disappear_then_error(
        candidate_parent: object, candidate_name: str, final_parent: object, final_name: str
    ) -> None:
        original_publish(candidate_parent, candidate_name, final_parent, final_name)  # type: ignore[arg-type]
        final = final_parent.path / final_name  # type: ignore[attr-defined]
        final.replace(displaced)
        raise OSError("injected unknown move outcome")

    monkeypatch.setattr(
        package_module, "_publish_directory_no_replace", commit_disappear_then_error
    )
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, outcome, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
        assert (displaced / "COMPLETE").exists()
    finally:
        evidence.close()


def test_replaced_candidate_is_preserved_instead_of_cleaned_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    replacement_payload = b"unrelated"

    def replace_candidate_then_fail(
        candidate_parent: object, candidate_name: str, _final_parent: object, _final_name: str
    ) -> None:
        candidate = candidate_parent.path / candidate_name  # type: ignore[attr-defined]
        displaced = candidate.with_name("owned-displaced.partial")
        candidate.replace(displaced)
        candidate.mkdir()
        (candidate / "replacement").write_bytes(replacement_payload)
        raise OSError("injected publication failure")

    monkeypatch.setattr(
        package_module, "_publish_directory_no_replace", replace_candidate_then_fail
    )
    try:
        with pytest.raises(PackageError):
            publisher.publish(request, outcome, evidence, metadata)
        replacement = next((tmp_path / "staging").rglob("replacement"))
        assert replacement.read_bytes() == replacement_payload
        assert next((tmp_path / "staging").rglob("owned-displaced.partial")).is_dir()
    finally:
        evidence.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX held-dirfd publication")
def test_posix_publication_uses_held_parent_after_ancestor_rename(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    final = tmp_path / "final"
    staging.mkdir()
    final.mkdir()
    candidate = staging / "candidate"
    candidate.mkdir()
    staging_guard = package_module._open_held_directory(staging)
    final_guard = package_module._open_held_directory(final)
    displaced = tmp_path / "displaced-final"
    try:
        final.replace(displaced)
        final.mkdir()
        package_module._publish_directory_no_replace(
            staging_guard, "candidate", final_guard, "published"
        )
        assert (displaced / "published").is_dir()
        assert not (final / "published").exists()
    finally:
        staging_guard.close()
        final_guard.close()


def test_row_controls_and_parsed_rows_must_all_agree(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    mismatched = SmartBiCliResult(outcome.batch_identity, 2, 2, outcome.health)
    publisher = _publisher(tmp_path)
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, mismatched, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.INVALID_INPUT
    finally:
        evidence.close()


@pytest.mark.parametrize("failure", ["copy", "write", "fsync", "verify", "publish"])
def test_prepublication_failures_clean_staging_and_never_expose_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    if failure == "copy":
        monkeypatch.setattr(
            package_module.CanonicalCsvEvidence,
            "copy_canonical_to",
            lambda _self, _path: (_ for _ in ()).throw(OSError()),
        )
    elif failure == "write":
        monkeypatch.setattr(
            package_module, "_write_bytes", lambda *_args: (_ for _ in ()).throw(OSError())
        )
    elif failure == "fsync":
        monkeypatch.setattr(
            package_module, "_fsync_file", lambda *_args: (_ for _ in ()).throw(OSError())
        )
    elif failure == "verify":
        monkeypatch.setattr(
            package_module,
            "verify_raw_package",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError()),
        )
    else:
        monkeypatch.setattr(
            package_module,
            "_publish_directory_no_replace",
            lambda *_args: (_ for _ in ()).throw(OSError()),
        )

    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, outcome, evidence, metadata)
    finally:
        evidence.close()

    partials = list((tmp_path / "staging").rglob("*.partial"))
    assert len(partials) == 1
    assert not list((tmp_path / "raw").rglob("run-0001"))
    if failure != "publish":
        assert exc_info.value.orphan is not None
        assert not (partials[0] / "COMPLETE").exists()
        with pytest.raises(Exception):
            verify_raw_package(partials[0], expected_version=1, max_bytes=10_000_000)


def test_candidate_name_replacement_is_never_touched_during_failure_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    replacement_payload = b"unrelated replacement"

    def replace_candidate_then_fail(candidate: Path, *_args: object) -> None:
        candidate.replace(candidate.with_name("owned-displaced.partial"))
        candidate.mkdir()
        (candidate / "replacement").write_bytes(replacement_payload)
        raise OSError("injected build failure")

    monkeypatch.setattr(package_module, "_build_candidate", replace_candidate_then_fail)
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, outcome, evidence, metadata)
        replacement = next((tmp_path / "staging").rglob("replacement"))
        assert replacement.read_bytes() == replacement_payload
        assert replacement.parent.name == "run-0001.partial"
        assert exc_info.value.orphan is not None
        assert not (replacement.parent / "COMPLETE").exists()
    finally:
        evidence.close()


def test_unsafe_segments_are_rejected(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(
        tmp_path, run_id="run-1", institution="../escape"
    )
    publisher = _publisher(tmp_path)
    try:
        with pytest.raises(PackageError):
            publisher.publish(request, outcome, evidence, metadata)
    finally:
        evidence.close()


def test_case_ambiguous_existing_directory_is_rejected(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path, institution="Inst")
    publisher = _publisher(tmp_path)
    (tmp_path / "raw" / "card_order2.v1").mkdir()
    (tmp_path / "raw" / "card_order2.v1" / "inst").mkdir()
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, outcome, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.UNSAFE_PATH
    finally:
        evidence.close()


def test_staging_and_raw_roots_must_share_a_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "staging"
    raw = tmp_path / "raw"
    staging.mkdir()
    raw.mkdir()
    original_stat = package_module.os.stat

    def different_devices(path: object, *args: object, **kwargs: object):
        value = original_stat(path, *args, **kwargs)
        if Path(path) == raw:
            values = list(value)
            values[2] = value.st_dev + 1
            return package_module.os.stat_result(values)
        return value

    monkeypatch.setattr(package_module.os, "stat", different_devices)
    with pytest.raises(PackageError) as exc_info:
        RawPackagePublisher(staging_root=staging, raw_root=raw, max_data_bytes=100)
    assert exc_info.value.code is PackageErrorCode.CROSS_VOLUME


def test_symlinked_managed_root_is_rejected(tmp_path: Path) -> None:
    real_staging = tmp_path / "real-staging"
    raw = tmp_path / "raw"
    real_staging.mkdir()
    raw.mkdir()
    linked = tmp_path / "linked-staging"
    try:
        linked.symlink_to(real_staging, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlink creation is not available")

    with pytest.raises(PackageError) as exc_info:
        RawPackagePublisher(staging_root=linked, raw_root=raw, max_data_bytes=100)
    assert exc_info.value.code is PackageErrorCode.UNSAFE_PATH


def test_actual_parent_volume_is_rechecked_immediately_before_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    original_volume = package_module._held_volume

    def changed_device(directory: object) -> int:
        value = original_volume(directory)  # type: ignore[arg-type]
        if directory.path.name == "2026-08-01" and "raw" in directory.path.parts:  # type: ignore[attr-defined]
            return value + 1
        return value

    monkeypatch.setattr(package_module, "_held_volume", changed_device)
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, outcome, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.CROSS_VOLUME
    finally:
        evidence.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-denying parent handles")
def test_final_parent_component_cannot_be_replaced_during_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    original_build = package_module._build_candidate
    replacement_denied = False

    def attempt_parent_replacement(*args: object, **kwargs: object) -> None:
        nonlocal replacement_denied
        original_build(*args, **kwargs)  # type: ignore[arg-type]
        parent = tmp_path / "raw" / "card_order2.v1" / "inst-001" / "2026-08-01"
        try:
            parent.replace(tmp_path / "escaped-parent")
        except OSError:
            replacement_denied = True

    monkeypatch.setattr(package_module, "_build_candidate", attempt_parent_replacement)
    try:
        published = publisher.publish(request, outcome, evidence, metadata)
        assert replacement_denied
        assert (tmp_path / "raw" / Path(published.relative_directory) / "COMPLETE").exists()
    finally:
        evidence.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-denying package handle")
def test_recovery_holds_one_package_directory_identity_during_all_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    published = publisher.publish(request, outcome, evidence, metadata)
    package_root = tmp_path / "raw" / Path(published.relative_directory)
    original_open = package_module._open_relative_regular
    replacement_denied = False
    attempted = False

    def attempt_replacement(directory: object, name: str) -> int:
        nonlocal attempted, replacement_denied
        descriptor = original_open(directory, name)  # type: ignore[arg-type]
        if not attempted:
            attempted = True
            try:
                package_root.replace(tmp_path / "recovery-displaced")
            except OSError:
                replacement_denied = True
        return descriptor

    monkeypatch.setattr(package_module, "_open_relative_regular", attempt_replacement)
    try:
        assert publisher.recover(request, outcome, evidence, metadata) == published
        assert replacement_denied
    finally:
        evidence.close()


def test_complete_fsync_failure_occurs_before_atomic_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    original_fsync = package_module._fsync_file
    rename_called = False

    def fail_complete_fsync(stream: object) -> None:
        if Path(stream.name).name == "COMPLETE":  # type: ignore[attr-defined]
            raise OSError("injected COMPLETE fsync failure")
        original_fsync(stream)

    def observe_rename(*_args: object) -> None:
        nonlocal rename_called
        rename_called = True

    monkeypatch.setattr(package_module, "_fsync_file", fail_complete_fsync)
    monkeypatch.setattr(package_module, "_publish_directory_no_replace", observe_rename)
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.publish(request, outcome, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.PUBLICATION_INDETERMINATE
        assert exc_info.value.orphan is not None
        assert not rename_called
    finally:
        evidence.close()


def test_every_artifact_is_fsynced_closed_and_verified_before_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    synced: list[str] = []
    events: list[str] = []
    original_fsync = package_module._fsync_file
    original_verify = package_module.verify_raw_package
    original_publish = package_module._publish_directory_no_replace

    def record_fsync(stream: object) -> None:
        original_fsync(stream)
        synced.append(Path(stream.name).name)  # type: ignore[attr-defined]

    def record_verify(*args: object, **kwargs: object):
        events.append("verify")
        return original_verify(*args, **kwargs)  # type: ignore[arg-type]

    def inspect_then_publish(
        candidate_parent: object, candidate_name: str, final_parent: object, final_name: str
    ) -> None:
        events.append("rename")
        candidate = candidate_parent.path / candidate_name  # type: ignore[attr-defined]
        for artifact in candidate.iterdir():
            probe = artifact.with_name(f"{artifact.name}.probe")
            artifact.replace(probe)
            probe.replace(artifact)
        original_publish(candidate_parent, candidate_name, final_parent, final_name)  # type: ignore[arg-type]

    monkeypatch.setattr(package_module, "_fsync_file", record_fsync)
    monkeypatch.setattr(package_module, "verify_raw_package", record_verify)
    monkeypatch.setattr(package_module, "_publish_directory_no_replace", inspect_then_publish)
    try:
        publisher.publish(request, outcome, evidence, metadata)
    finally:
        evidence.close()

    assert set(synced) == {
        "manifest.json",
        "cli-result.json",
        "producer-result.json",
        "producer-result.json.sha256",
        "data.csv.sha256",
        "source-export.csv.sha256",
        "source-evidence.json",
        "COMPLETE",
    }
    assert events == ["verify", "rename"]


def test_recovery_rejects_linked_producer_evidence(tmp_path: Path) -> None:
    request, outcome, metadata, evidence = _inputs(tmp_path)
    publisher = _publisher(tmp_path)
    published = publisher.publish(request, outcome, evidence, metadata)
    package_root = tmp_path / "raw" / Path(published.relative_directory)
    source = package_root / "source-evidence.json"
    target = tmp_path / "outside-source-evidence.json"
    target.write_bytes(source.read_bytes())
    source.unlink()
    try:
        source.symlink_to(target)
    except OSError:
        evidence.close()
        pytest.skip("file symlink creation is not available")
    try:
        with pytest.raises(PackageError) as exc_info:
            publisher.recover(request, outcome, evidence, metadata)
        assert exc_info.value.code is PackageErrorCode.PACKAGE_CONFLICT
    finally:
        evidence.close()
