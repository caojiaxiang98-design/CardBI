"""Non-secret managed capability identity shared by P0 control-plane boundaries."""

from dataclasses import dataclass
from collections.abc import Mapping
from typing import cast


@dataclass(frozen=True, slots=True)
class P0CapabilityBinding:
    capability_profile_id: str
    capability_profile_sha256: str
    profile_contract: str
    profile_root_identity_sha256: str
    profile_root_acl_sha256: str
    profile_mode: str

    def __post_init__(self) -> None:
        if (
            type(self.capability_profile_id) is not str
            or self.capability_profile_id != "smartbi-native-query-v1"
            or type(self.profile_contract) is not str
            or self.profile_contract != "cli-existing-encrypted-profile-v1"
            or type(self.profile_mode) is not str
            or self.profile_mode != "managed-service"
        ):
            raise ValueError("p0.invalid_managed_binding")
        for name in (
            "capability_profile_sha256",
            "profile_root_identity_sha256",
            "profile_root_acl_sha256",
        ):
            value = getattr(self, name)
            if (
                type(value) is not str
                or len(value) != 64
                or any(c not in "0123456789abcdef" for c in value)
            ):
                raise ValueError("p0.invalid_managed_binding")

    def mapping(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


BINDING_SELECT = (
    "attestation_version,"
    + ",".join(
        f"LOWER(HEX({name})) {name}" if name.endswith("sha256") else name
        for name in P0CapabilityBinding.__dataclass_fields__
    )
    + ","
)
BINDING_PARAMETERS = ",".join(":" + name for name in P0CapabilityBinding.__dataclass_fields__)


def binding_from_row(row: Mapping[str, object]) -> P0CapabilityBinding | None:
    """Preserve historical NULL; reject partial evidence rather than inventing it."""
    values = {name: row.get(name) for name in P0CapabilityBinding.__dataclass_fields__}
    if row.get("attestation_version") is None and all(value is None for value in values.values()):
        return None
    if type(row.get("attestation_version")) is not int or row["attestation_version"] != 2:
        raise ValueError("p0.invalid_binding_version")
    return P0CapabilityBinding(**cast(dict[str, str], values))
