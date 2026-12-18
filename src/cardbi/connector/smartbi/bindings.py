"""Dependency-light assembly of approved profile and artifact inspections."""

from cardbi.connector.smartbi.artifact import SmartBiArtifactInspector, read_artifact_version
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
from cardbi.connector.smartbi.settings import SmartBiSettings


def existing_profile(settings: SmartBiSettings) -> ExistingCliProfileBinding:
    return ExistingCliProfileBinding(
        settings.profile_root,
        settings.account_key,
        settings.profile_mode,
        "cli-existing-encrypted-profile-v1",
    )


def artifact_inspector(settings: SmartBiSettings) -> SmartBiArtifactInspector:
    return SmartBiArtifactInspector(
        settings.executable,
        settings.executable_sha256,
        settings.capability_profile_path,
        settings.capability_profile_sha256,
        lambda held, args: read_artifact_version(settings.executable, held, args),
    )
