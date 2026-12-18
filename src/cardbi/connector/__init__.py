"""Infrastructure-independent source extraction contracts."""

from typing import TYPE_CHECKING

from cardbi.connector.models import ExtractionRequest, ExtractionResult, ExtractionStatus
from cardbi.connector.source_extractor import SourceExtractor

if TYPE_CHECKING:
    from cardbi.connector.smartbi.service import SmartBiCliExtractor

__all__ = [
    "ExtractionRequest",
    "ExtractionResult",
    "ExtractionStatus",
    "SourceExtractor",
    "SmartBiCliExtractor",
]


def __getattr__(name: str) -> object:
    """Load the concrete SmartBI adapter only when callers explicitly request it."""
    if name == "SmartBiCliExtractor":
        from cardbi.connector.smartbi.service import SmartBiCliExtractor

        return SmartBiCliExtractor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
