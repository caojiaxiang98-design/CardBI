"""Explicitly synthetic local contract fixtures; no files, CLI, DB or profiles."""

from datetime import UTC, date, datetime

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_facts import FactDimensions
from cardbi.contracts.report_input import DateWindow
from cardbi.contracts.report_metrics import ReportFilters
from cardbi.local_validation.contracts import (
    LocalAttemptState,
    LocalCleanupProof,
    LocalErrorCode,
    LocalLaunchKey,
    LocalReuseKey,
    LocalSourceEvidence,
)
from cardbi.contracts.report_input import BuildMode

SYNTHETIC = True
AUB = "100570000001"
SWIFTPASS = "101590000109"
NOW = datetime(2026, 10, 19, tzinfo=UTC)
TODAY = date(2026, 10, 19)
WINDOW = DateWindow(date(2026, 10, 17), date(2026, 10, 18))


def principal() -> Principal:
    return Principal("synthetic-admin", ApplicationRole.ADMINISTRATOR, (AUB, SWIFTPASS))


def filters(window: DateWindow = WINDOW) -> ReportFilters:
    return ReportFilters(window, (AUB, SWIFTPASS), (), (), (), (), (), (), (), ())


def dimensions() -> FactDimensions:
    return FactDimensions(
        date(2026, 10, 17),
        12,
        AUB,
        "0001",
        "0002",
        "0003",
        "USD",
        "消费",
        "synthetic-card",
        "unknown",
        "unknown",
        "0004",
        "unknown",
    )


def source_evidence() -> LocalSourceEvidence:
    key = LocalLaunchKey(BuildMode.LOCAL_NONFORMAL, "card_order2.v1", AUB, WINDOW.start)
    reuse = LocalReuseKey(key, "synthetic-binding", "a" * 64, "b" * 64, "v1", "v1")
    cleanup = LocalCleanupProof("synthetic-attempt", NOW, 0, True, True, "c" * 64)
    return LocalSourceEvidence(
        "synthetic-attempt",
        reuse,
        LocalAttemptState.FAILED,
        NOW,
        NOW,
        "d" * 64,
        None,
        None,
        None,
        None,
        cleanup,
        1,
        False,
        False,
        LocalErrorCode.SOURCE_FAILED,
    )
