"""Task8 native P0 assembly regressions; no real executable or source."""

import ast
from pathlib import Path

from cardbi.operations import p0_validate


def test_execute_assembles_native_managed_extractor_without_legacy_credentials() -> None:
    tree = ast.parse(Path(p0_validate.__file__).read_text(encoding="utf-8"))
    names = {node.name for node in ast.walk(tree) if isinstance(node, ast.alias)}
    assert "SmartBiSecret" not in names
    assert "HistoricalRawPackagePublisher" not in names
    assert "RawPackagePublisher" in names
    constructors = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "SmartBiCliExtractor"
    ]
    assert len(constructors) == 1
    assert {kw.arg for kw in constructors[0].keywords} >= {
        "settings",
        "profile_binding",
        "artifact_inspector",
        "ledger",
        "publisher",
        "clock",
    }


def test_readiness_payload_accepts_capability_binding_failure() -> None:
    p0_validate._validate_readiness_payload(
        {
            "ready": False,
            "capability_state": "unavailable",
            "readiness_sha256": None,
            "attestation_sha256": None,
            "finding_codes": ["capability_binding"],
            "unit_count": None,
            "census": None,
        }
    )
