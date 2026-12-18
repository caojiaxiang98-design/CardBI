"""Synthetic revision10 evidence; no profile paths, account keys or source calls."""

from cardbi.p0.binding import P0CapabilityBinding

BINDING = P0CapabilityBinding(
    "smartbi-native-query-v1",
    "4" * 64,
    "cli-existing-encrypted-profile-v1",
    "5" * 64,
    "6" * 64,
    "managed-service",
)
BINDING_SQL = ",".join("'" + value + "'" for value in BINDING.mapping().values())
APPROVAL_BINDING_SQL = "'" + "c" * 64 + "','1.0.0'," + BINDING_SQL
