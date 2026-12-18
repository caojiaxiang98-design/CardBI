"""Task8 control-plane contracts, using synthetic evidence only."""

from dataclasses import replace
import json

import pytest

from cardbi.p0.attestation import ManagedNodeAttestation, ManagedNodeAttestationV2
from tests.unit.p0.test_attestation import _values, EXPECTED_BODY


def v2(**changes: object) -> ManagedNodeAttestationV2:
    values = dict(
        capability_profile_id="smartbi-native-query-v1",
        capability_profile_sha256="4" * 64,
        profile_contract="cli-existing-encrypted-profile-v1",
        profile_root_identity_sha256="5" * 64,
        profile_root_acl_sha256="6" * 64,
        profile_mode="managed-service",
    )
    values.update(changes)
    return ManagedNodeAttestationV2.create(**_values(), **values)


def test_v1_canonical_bytes_are_unchanged() -> None:
    old = ManagedNodeAttestation.create(**_values())
    assert old.canonical_body_bytes() == EXPECTED_BODY
    assert ManagedNodeAttestation.from_json_bytes(old.to_json_bytes()) == old


def test_v2_explicit_discriminator_and_future_version_replay() -> None:
    evidence = v2()
    evidence = ManagedNodeAttestationV2.create(
        **dict(_values(), cli_version="future release 2077+vendor"),
        **{name: getattr(evidence, name) for name in evidence.binding_fields},
    )
    assert json.loads(evidence.to_json_bytes())["schema_version"] == 2
    assert ManagedNodeAttestation.from_json_bytes(evidence.to_json_bytes()) == evidence
    assert (
        evidence.attestation_sha256 != ManagedNodeAttestation.create(**_values()).attestation_sha256
    )


@pytest.mark.parametrize(
    "name,value",
    [
        ("profile_mode", "personal-nonformal"),
        ("profile_root_acl_sha256", None),
        ("capability_profile_sha256", "bad"),
        ("capability_profile_id", "unknown"),
        ("profile_contract", "plaintext"),
    ],
)
def test_v2_rejects_unbound_or_personal_evidence(name: str, value: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        v2(**{name: value})


def test_v2_digest_covers_each_binding_field() -> None:
    evidence = v2()
    for name in (
        "capability_profile_sha256",
        "profile_root_identity_sha256",
        "profile_root_acl_sha256",
    ):
        with pytest.raises(ValueError):
            replace(evidence, **{name: "7" * 64})


def test_v2_cannot_serialize_as_v1() -> None:
    evidence = v2()
    raw = json.loads(evidence.to_json_bytes())
    del raw["schema_version"]
    with pytest.raises(ValueError):
        ManagedNodeAttestation.from_json_bytes(json.dumps(raw).encode())


def test_historical_attestation_has_no_new_readiness_authority() -> None:
    from tests.unit.p0.test_readiness import _Probe, _snapshot, _service
    from cardbi.p0.contract import build_round3_manifest

    manifest = build_round3_manifest()
    node = ManagedNodeAttestation.create(**_values())
    report = _service(manifest, _Probe(_snapshot(manifest)), attestation=node).check(manifest)
    assert "capability_binding" in report.finding_codes


def test_future_opaque_report_version_is_accepted() -> None:
    from cardbi.p0.report import P0UnitReport, SourceEffect, RawState, InputState, CampaignState

    report = P0UnitReport(
        1,
        SourceEffect.NOT_ATTEMPTED,
        RawState.ABSENT,
        InputState.ABSENT,
        CampaignState.OPEN,
        cli_version="future release 2077+vendor",
    )
    assert report.cli_version == "future release 2077+vendor"


def test_profile_observation_is_digest_only_and_detects_acl_drift(tmp_path, monkeypatch) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace
    from cardbi.p0.profile_evidence import observe_profile_binding

    root = tmp_path / "private-profile-marker"
    root.mkdir()
    (root / ".smartbiaic").mkdir()
    config = root / ".smartbiaic/config.json"
    config.write_bytes(b"synthetic-encrypted-profile")

    @contextmanager
    def held():
        yield root

    profile = SimpleNamespace(profile_root=root, held_for_run=held)
    evidence = observe_profile_binding(profile, v2().binding)
    assert "private-profile-marker" not in repr(evidence)
    assert evidence.capability_profile_sha256 == v2().capability_profile_sha256
    assert evidence.profile_root_identity_sha256 != v2().profile_root_identity_sha256
    from cardbi.p0 import profile_evidence

    actual_acl_bytes = profile_evidence._acl_bytes
    monkeypatch.setattr(
        profile_evidence, "_acl_bytes", lambda path: actual_acl_bytes(path) + b"changed-acl"
    )
    changed = observe_profile_binding(profile, v2().binding)
    assert changed.profile_root_identity_sha256 == evidence.profile_root_identity_sha256
    assert changed.profile_root_acl_sha256 != evidence.profile_root_acl_sha256


def test_p0_profile_boundary_rechecks_approved_digest_at_launch(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from cardbi.p0 import profile_evidence

    approved = v2().binding
    profile = SimpleNamespace(profile_root=tmp_path, assert_identity=lambda: None)
    boundary = profile_evidence.ApprovedP0ProfileBinding(profile, approved)
    monkeypatch.setattr(profile_evidence, "_observe_root", lambda root, expected: expected)
    boundary.assert_identity()
    monkeypatch.setattr(
        profile_evidence,
        "_observe_root",
        lambda root, expected: replace(expected, profile_root_acl_sha256="7" * 64),
    )
    with pytest.raises(ValueError, match="p0.profile_binding_mismatch"):
        boundary.assert_identity()


def test_historical_sql_binding_stays_none_and_partial_v2_fails() -> None:
    from cardbi.p0.binding import binding_from_row

    assert binding_from_row({"attestation_version": None}) is None
    with pytest.raises(ValueError):
        binding_from_row({"attestation_version": 2, "capability_profile_sha256": "4" * 64})
    assert binding_from_row({"attestation_version": 2, **v2().binding.mapping()}) == v2().binding
