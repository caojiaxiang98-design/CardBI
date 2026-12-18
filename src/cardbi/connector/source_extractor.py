"""Replaceable interface for producing immutable RAW source packages."""

from typing import Protocol

from cardbi.connector.models import ExtractionRequest, ExtractionResult


class SourceExtractor(Protocol):
    """Structural contract implemented by source-specific extractors."""

    def extract(self, request: ExtractionRequest) -> ExtractionResult:
        """Extract one attempt and return its infrastructure-neutral result."""
        ...
