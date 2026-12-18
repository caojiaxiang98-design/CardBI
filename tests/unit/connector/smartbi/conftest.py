"""Synthetic approved bindings; never invoke a real executable or read a user profile."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path

import pytest

from cardbi.connector.smartbi.artifact import SmartBiArtifactInspector
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile, SmartBiProfileMode
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
from cardbi.connector.smartbi.settings import SmartBiSettings


@dataclass
class SyntheticRuntime:
    settings: SmartBiSettings
    inspector: SmartBiArtifactInspector
    now: datetime

    def binding(self, mode=SmartBiProfileMode.PERSONAL_NONFORMAL):
        return ExistingCliProfileBinding(
            self.settings.profile_root,
            self.settings.account_key,
            mode,
            "cli-existing-encrypted-profile-v1",
            acl_verifier=lambda _: True,
        )


@pytest.fixture
def synthetic_runtime(tmp_path: Path) -> SyntheticRuntime:
    now = datetime(2026, 9, 23, 1, tzinfo=UTC)
    executable = tmp_path / "synthetic-cli.bin"
    executable.write_bytes(b"synthetic-inert-not-an-executable")
    capability = SmartBiCliCapabilityProfile(
        1,
        "smartbi-native-query-v1",
        "business-view-query-v1",
        "native-ok-data-meta-v1",
        "explicit-limit-zero-v1",
        "exact-card-order2-header-detect-v1",
        "cli-existing-encrypted-profile-v1",
    )
    path = tmp_path / "capability.json"
    path.write_bytes(capability.canonical_bytes())
    root = tmp_path / "existing-profile"
    (root / ".smartbiaic").mkdir(parents=True)
    (root / ".smartbiaic" / "config.json").write_bytes(b"synthetic-opaque-encrypted-provisioning")
    settings = SmartBiSettings(
        executable,
        tmp_path / "raw",
        tmp_path / "staging",
        tmp_path / "temp",
        "synthetic-node",
        30,
        1,
        60,
        capability_profile_path=path,
        capability_profile_sha256=capability.sha256,
        profile_mode=SmartBiProfileMode.PERSONAL_NONFORMAL,
        profile_root=root,
        account_key="synthetic-private-account",
        tool_expires_at=now + timedelta(days=30),
        credential_expires_at=now + timedelta(days=1),
        executable_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
    )
    inspector = SmartBiArtifactInspector(
        executable,
        settings.executable_sha256,
        path,
        capability.sha256,
        lambda held, args: b"future-synthetic-2099.1\n",
    )
    return SyntheticRuntime(settings, inspector, now)
