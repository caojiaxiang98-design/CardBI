"""Read-only cleanup boundary, actual synthetic children and typed test ACL facts."""

from dataclasses import replace
from datetime import UTC, datetime
import importlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.unit.local_validation.test_source import setup
from tests.unit.local_validation.test_report_artifact_store import stored_bytes

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows synthetic processes")


def inspector(store):
    return importlib.import_module(
        "cardbi.local_validation.native_cleanup"
    ).ProtectedLocalNativeCleanupInspector(
        store,
        clock=lambda: datetime(2026, 10, 20, tzinfo=UTC),
    )


def test_inspector_missing_protected_containment_stays_unknown_without_launch(
    tmp_path: Path,
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    boundary = inspector(store)
    before = stored_bytes(settings.evidence_root)
    proof = boundary.inspect_local_cleanup(attempt)
    assert proof.active_process_count is None and proof.containment_verified is False
    assert proof.remote_effect_unknown is True
    assert proof.checked_at_utc == datetime(2026, 10, 20, tzinfo=UTC)
    assert not child.counter.exists() and ledger.reservations == 0
    assert stored_bytes(settings.evidence_root) == before
    assert not hasattr(boundary, "run") and not hasattr(boundary, "_process")
    assert not hasattr(boundary, "_repository")


def test_inspector_uses_authentic_historical_zero_and_rejects_changed_attempt(
    tmp_path: Path,
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    runner.run(attempt, context)  # only the actual synthetic Python fixture may launch
    before = stored_bytes(settings.evidence_root)
    proof = inspector(store).inspect_local_cleanup(attempt)
    assert proof.active_process_count == 0 and proof.containment_verified is True
    assert proof.remote_effect_unknown is True
    changed = replace(attempt, job_id="different-synthetic-job")
    unknown = inspector(store).inspect_local_cleanup(changed)
    assert unknown.active_process_count is None and unknown.containment_verified is False
    assert unknown.remote_effect_unknown is True
    assert child.counter.read_text() == "1" and ledger.reservations == 1
    assert stored_bytes(settings.evidence_root) == before


def test_inspector_tampered_containment_is_unknown_and_never_repairs(tmp_path: Path) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    runner.run(attempt, context)
    path = settings.evidence_root / attempt.attempt_id / "contained.json"
    path.write_bytes(path.read_bytes().replace(b'"process_id":', b'"wrong_process_id":'))
    before = stored_bytes(settings.evidence_root)
    proof = inspector(store).inspect_local_cleanup(attempt)
    assert proof.active_process_count is None and proof.containment_verified is False
    assert child.counter.read_text() == "1" and ledger.reservations == 1
    assert stored_bytes(settings.evidence_root) == before


def test_boundary_modules_import_without_loading_source_runner() -> None:
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from cardbi.local_validation.native_cleanup import ProtectedLocalNativeCleanupInspector
from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactReader
assert 'cardbi.local_validation.source' not in sys.modules
assert not hasattr(ProtectedLocalNativeCleanupInspector, 'run')
assert not hasattr(ProtectedLocalReportArtifactReader, 'stage')
print('BOUNDARIES_NO_RUNNER')
"""
    child = subprocess.run(
        [sys.executable, "-I", "-c", code, str(Path.cwd() / "src")],
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert (
        child.stdout == b"BOUNDARIES_NO_RUNNER\r\n"
        if os.name == "nt"
        else child.stdout == b"BOUNDARIES_NO_RUNNER\n"
    )
    assert child.stderr == b""
