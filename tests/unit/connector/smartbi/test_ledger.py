"""Unit contract for the managed SmartBI extraction ledger."""

from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from cardbi.connector.smartbi.ledger import (
    AttemptOutcome,
    OrphanIdentity,
    PackageEvidence,
    UnitIdentity,
)
from cardbi.connector.smartbi.package import (
    ManagedPackageOrphanReclaimer,
    OrphanReclaimDisposition,
    PackageOrphanIdentity,
)


UTC = timezone.utc


def test_unit_identity_rejects_unbounded_or_path_like_business_ids() -> None:
    for value in ("", "../secret", "a/b", "x" * 256):
        with pytest.raises(ValueError, match="safe identity"):
            UnitIdentity(value, "institution", date(2026, 9, 23))


def test_package_evidence_requires_relative_identity_digest_and_utc_time() -> None:
    with pytest.raises(ValueError, match="relative package identity"):
        PackageEvidence("D:/raw/package", "a" * 64, datetime.now(UTC))
    with pytest.raises(ValueError, match="sha256"):
        PackageEvidence("source/inst/2026-09-23/run", "not-a-digest", datetime.now(UTC))
    with pytest.raises(ValueError, match="UTC-aware"):
        PackageEvidence("source/inst/2026-09-23/run", "a" * 64, datetime.now())


def test_package_evidence_requires_complete_equal_verified_counts() -> None:
    evidence = PackageEvidence(
        "source/inst/2026-09-23/run",
        "a" * 64,
        datetime.now(UTC),
        7,
        7,
        7,
        7,
    )
    assert evidence.manifest_raw_row_count == 7
    with pytest.raises(ValueError, match="counts"):
        PackageEvidence(
            "source/inst/2026-09-23/run",
            "a" * 64,
            datetime.now(UTC),
            7,
            7,
            6,
            7,
        )


def test_attempt_outcome_bounds_safe_codes_and_orphan_identity() -> None:
    with pytest.raises(ValueError, match="safe error code"):
        AttemptOutcome.failed("pass" + "word=secret")
    with pytest.raises(ValueError, match="relative orphan identity"):
        OrphanIdentity("C:/staging/run.partial", 1, 2)
    outcome = AttemptOutcome.failed(
        "PACKAGE_WRITE_FAILED", orphan=OrphanIdentity("run-01.partial", 42, 84)
    )
    assert outcome.safe_error_code == "PACKAGE_WRITE_FAILED"
    assert outcome.orphan == OrphanIdentity("run-01.partial", 42, 84)


def test_retained_copy_orphan_accepts_real_task5_name_and_preserves_kind() -> None:
    identity = OrphanIdentity(
        ".cardbi-copy-0123456789abcdef",
        42,
        84,
        kind="retained_copy_file",
        location="managed_staging",
    )

    assert identity.kind.value == "retained_copy_file"
    assert identity.location.value == "managed_staging"


def test_managed_orphan_reclaimer_retains_replacement(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    candidate = staging / "run.partial"
    candidate.mkdir()
    recorded = candidate.stat()
    candidate.rename(staging / "original.partial")
    candidate.mkdir()
    reclaimer = ManagedPackageOrphanReclaimer(staging, max_scan_entries=10)

    result = reclaimer.reclaim(
        PackageOrphanIdentity("run.partial", recorded.st_dev, recorded.st_ino), "a" * 32
    )

    assert result is OrphanReclaimDisposition.REPLACED
    assert candidate.is_dir()
