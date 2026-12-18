"""Managed SmartBI connector configuration surface."""

from importlib import import_module
from typing import TYPE_CHECKING

from cardbi.connector.smartbi.capability import (
    SmartBiCliCapabilityProfile as SmartBiCliCapabilityProfile,
    SmartBiProfileMode as SmartBiProfileMode,
    load_capability_profile as load_capability_profile,
)
from cardbi.connector.smartbi.settings import SmartBiSettings

if TYPE_CHECKING:
    from cardbi.connector.smartbi.service import (
        BoundedRetryPolicy,
        RetryPolicy,
        SmartBiCliExtractor,
    )
    from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence, SmartBiArtifactInspector
    from cardbi.connector.smartbi.profile import ExistingCliProfileBinding

__all__ = [
    "BoundedRetryPolicy",
    "RetryPolicy",
    "SmartBiCliExtractor",
    "SmartBiSettings",
    "SmartBiArtifactEvidence",
    "SmartBiArtifactInspector",
    "ExistingCliProfileBinding",
]


def __getattr__(name: str) -> object:
    """Load executable exports only when a caller explicitly requests them."""
    modules = {
        "BoundedRetryPolicy": "service",
        "RetryPolicy": "service",
        "SmartBiCliExtractor": "service",
        "SmartBiArtifactEvidence": "artifact",
        "SmartBiArtifactInspector": "artifact",
        "ExistingCliProfileBinding": "profile",
    }
    if name not in modules:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f"cardbi.connector.smartbi.{modules[name]}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
