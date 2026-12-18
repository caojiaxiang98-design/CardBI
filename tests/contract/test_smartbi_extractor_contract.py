from dataclasses import asdict
from datetime import UTC, date, datetime
import inspect
import json
from typing import Callable, get_type_hints

from cardbi.connector import ExtractionRequest, ExtractionResult, ExtractionStatus, SourceExtractor
from cardbi.connector.smartbi import SmartBiCliExtractor
from cardbi.contracts import BatchIdentity


def test_smartbi_cli_extractor_structurally_satisfies_source_extractor() -> None:
    factory: Callable[..., SourceExtractor] = SmartBiCliExtractor
    assert factory is SmartBiCliExtractor
    signature = inspect.signature(SmartBiCliExtractor.extract)
    assert tuple(signature.parameters) == ("self", "request")
    hints = get_type_hints(SmartBiCliExtractor.extract)
    assert hints == {"request": ExtractionRequest, "return": ExtractionResult}


def test_native_managed_constructor_and_nonformal_effect_boundary() -> None:
    from cardbi.connector.smartbi.probe import SmartBiCliProbe, SmartBiProbeSummary
    from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
    from cardbi.connector.smartbi.artifact import SmartBiArtifactInspector

    parameters = inspect.signature(SmartBiCliExtractor).parameters
    assert "secret" not in parameters and "credential_factory" not in parameters
    hints = get_type_hints(SmartBiCliExtractor.__init__)
    assert hints["profile_binding"] is ExistingCliProfileBinding
    assert hints["artifact_inspector"] is SmartBiArtifactInspector
    probe_hints = get_type_hints(SmartBiCliProbe.probe)
    assert probe_hints["return"] is SmartBiProbeSummary
    assert not issubclass(SmartBiProbeSummary, ExtractionResult)


def test_public_extractor_result_repr_and_serialization_are_redacted() -> None:
    request = ExtractionRequest(
        BatchIdentity("source", "institution", date(2026, 9, 23)),
        "run",
        1,
        {},
    )
    result = ExtractionResult(
        status=ExtractionStatus.FAILED,
        package_directory=None,
        raw_row_count=0,
        started_at=datetime(2026, 9, 23, tzinfo=UTC),
        finished_at=datetime(2026, 9, 23, tzinfo=UTC),
        safe_error_code="SMARTBI_AUTHENTICATION_FAILED",
        attempts_used=1,
    )
    rendered = repr(result) + json.dumps(asdict(result), default=str)
    assert request.run_id == "run"
    for secret in ("password", "Authorization", "C:\\private", "https://smartbi"):
        assert secret not in rendered
