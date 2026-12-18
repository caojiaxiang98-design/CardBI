import hashlib
import json
from pathlib import Path
import os
import subprocess

import pytest

from cardbi.connector.smartbi.capability import (
    SmartBiCliCapabilityProfile,
    load_capability_profile,
)
from cardbi.connector.smartbi.settings import SmartBiSettings


CANONICAL = b'{"schemaVersion":1,"profileId":"smartbi-native-query-v1","commandContract":"business-view-query-v1","resultContract":"native-ok-data-meta-v1","fullExportContract":"explicit-limit-zero-v1","encodingContract":"exact-card-order2-header-detect-v1","profileContract":"cli-existing-encrypted-profile-v1"}\n'


def test_closed_profile_round_trip_and_digest() -> None:
    profile = SmartBiCliCapabilityProfile.from_json_bytes(CANONICAL)
    assert profile.canonical_bytes() == CANONICAL
    assert profile.sha256 == hashlib.sha256(CANONICAL).hexdigest()
    assert profile.profile_id == "smartbi-native-query-v1"
    shipped = (
        Path(__file__).resolve().parents[4]
        / "ops/smartbi/capability-profiles/smartbi-native-query-v1.json"
    )
    assert load_capability_profile(shipped, profile.sha256) == profile


@pytest.mark.parametrize(
    "data",
    [
        b" " + CANONICAL,
        CANONICAL + b"\n",
        b"\xef\xbb\xbf" + CANONICAL,
        CANONICAL.replace(b'"schemaVersion":1,', b'"schemaVersion":1,"schemaVersion":1,'),
        CANONICAL.replace(b'"profileId":', b'"toolVersion":"9.9.9","profileId":'),
        CANONICAL.replace(b'"profileId":"smartbi-native-query-v1",', b""),
        CANONICAL.replace(b'"business-view-query-v1"', b'"--arbitrary-template"'),
        CANONICAL.replace(b'"native-ok-data-meta-v1"', b'"$.rows"'),
        CANONICAL.replace(b'"explicit-limit-zero-v1"', b'"/tmp/export"'),
        CANONICAL.replace(b'"exact-card-order2-header-detect-v1"', b'".*"'),
        CANONICAL.replace(b'"cli-existing-encrypted-profile-v1"', b'"/tmp/profile"'),
        CANONICAL.replace(b'"schemaVersion":1', b'"schemaVersion":true'),
        CANONICAL + b"\xff",
        json.dumps(json.loads(CANONICAL), indent=2).encode(),
    ],
)
def test_rejects_noncanonical_or_open_profile(data: bytes) -> None:
    with pytest.raises(ValueError):
        SmartBiCliCapabilityProfile.from_json_bytes(data)


def test_loader_binds_exact_digest(tmp_path: Path) -> None:
    path = tmp_path / "profile.json"
    path.write_bytes(CANONICAL)
    expected = hashlib.sha256(CANONICAL).hexdigest()
    assert load_capability_profile(path, expected).sha256 == expected
    with pytest.raises(ValueError):
        load_capability_profile(path, "0" * 64)


def test_loader_rejects_directory_and_link(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        load_capability_profile(tmp_path, "0" * 64)
    target = tmp_path / "target.json"
    target.write_bytes(CANONICAL)
    link = tmp_path / "link.json"
    try:
        link.symlink_to(target)
    except OSError:
        if os.name != "nt":
            raise
        linked_dir = tmp_path / "junction"
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(linked_dir), str(tmp_path)],
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0
        link = linked_dir / target.name
    with pytest.raises(ValueError):
        load_capability_profile(link, hashlib.sha256(CANONICAL).hexdigest())


@pytest.mark.parametrize("reported_version", ["1.0.0", "9999.42.7-future"])
def test_reported_version_cannot_select_or_change_bound_capability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reported_version: str
) -> None:
    capability_path = tmp_path / "capability.json"
    capability_path.write_bytes(CANONICAL)
    expected_digest = hashlib.sha256(CANONICAL).hexdigest()
    values = {
        "CARDBI_SMARTBI_EXECUTABLE": str(tmp_path / "smartbi.exe"),
        "CARDBI_SMARTBI_RAW_ROOT": str(tmp_path / "raw"),
        "CARDBI_SMARTBI_STAGING_ROOT": str(tmp_path / "staging"),
        "CARDBI_SMARTBI_TEMP_ROOT": str(tmp_path / "temp"),
        "CARDBI_SMARTBI_NODE_ID": "test-node",
        "CARDBI_SMARTBI_TIMEOUT_SECONDS": "30",
        "CARDBI_SMARTBI_MAX_ATTEMPTS": "1",
        "CARDBI_SMARTBI_LEASE_SECONDS": "60",
        "CARDBI_SMARTBI_CAPABILITY_PROFILE": str(capability_path),
        "CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256": expected_digest,
        "CARDBI_SMARTBI_PROFILE_MODE": "managed-service",
        "CARDBI_SMARTBI_PROFILE_ROOT": str(tmp_path / "encrypted-profile"),
        "CARDBI_SMARTBI_ACCOUNT_KEY": "synthetic-key",
        "CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC": "2099-01-01T00:00:00Z",
        "CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC": "2099-01-01T00:00:00Z",
        "CARDBI_SMARTBI_EXECUTABLE_SHA256": "a" * 64,
        "CARDBI_SMARTBI_TOOL_VERSION": reported_version,
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    settings = SmartBiSettings.from_env()
    selected = load_capability_profile(
        settings.capability_profile_path, settings.capability_profile_sha256
    )

    assert selected.profile_id == "smartbi-native-query-v1"
    assert selected.command_contract == "business-view-query-v1"
    assert selected.result_contract == "native-ok-data-meta-v1"
    assert selected.sha256 == expected_digest
