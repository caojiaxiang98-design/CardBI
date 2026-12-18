"""Requested business-day coverage from immutable input receipts, never row counts."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow, InputEvidence
from cardbi.contracts.report_input import (
    BuildMode,
    CapabilityState,
    DateWindow,
    SafeCode,
    SnapshotContractError,
    SourceTimeState,
    _reject,
)
from cardbi.contracts.report_metrics import ReportRequest
from cardbi.contracts.report_models import CoverageCell, CoverageResult
from cardbi.reporting.qualification import PRIMARY_TRANSACTION_SOURCE
from cardbi.warehouse.inputs import _accepted_digest, _member_digest, validate_fixed_inputs


def _days(window: DateWindow) -> tuple[date, ...]:
    return tuple(
        window.start + timedelta(days=offset)
        for offset in range((window.end - window.start).days + 1)
    )


def _quality_reasons(evidence: InputEvidence) -> tuple[str, ...]:
    reasons: list[str] = []
    if not evidence.complete or evidence.raw_count != evidence.parsed_count:
        reasons.append(SafeCode.COVERAGE_INCOMPLETE.value)
    if evidence.conflict_count:
        reasons.append(SafeCode.CONFLICTING_VERSION.value)
    if evidence.quarantined_count:
        reasons.append(SafeCode.PARTIAL_QUARANTINE.value)
    # Asia/Shanghai is the approved extraction business-day control. It does not
    # confirm source event time or introduce a lateness tolerance/operational SLA.
    end = datetime.combine(
        evidence.selection.batch_identity.business_date,
        time.min,
        tzinfo=ZoneInfo("Asia/Shanghai"),
    ) + timedelta(days=1)
    if evidence.committed_at_utc < end.astimezone(UTC):
        reasons.append(SafeCode.OBSERVATION_INCOMPLETE.value)
    return tuple(reasons)


def _verify_members(bundle: FixedInputBundle) -> None:
    """Reuse Task 2 integrity checks while retaining incomplete units as restrictions."""
    try:
        validate_fixed_inputs(bundle)
    except SnapshotContractError as error:
        if error.code != SafeCode.COVERAGE_INCOMPLETE.value:
            raise
    # Task 2 stops at the first incomplete extraction. Verify every digest as well,
    # including later/partial/zero members; incompleteness never excuses tampering.
    members: dict[str, list[FixedInputRow]] = {
        item.selection.input_version_id: [] for item in bundle.evidence
    }
    for row in bundle.rows:
        members[row.selection.input_version_id].append(row)
    for item in bundle.evidence:
        item.__post_init__()
        rows = members[item.selection.input_version_id]
        if any(row.committed_at_utc > item.committed_at_utc for row in rows):
            _reject(SafeCode.INVALID_TIME)
        if item.member_sha256 != _member_digest(
            item.selection.input_version_id,
            (row.record.row_version_id for row in rows),
        ):
            _reject(SafeCode.MEMBER_MISMATCH)
        if item.selection.accepted_content_sha256 != _accepted_digest(row.record for row in rows):
            _reject(SafeCode.DIGEST_MISMATCH)


def evaluate_coverage(bundle: FixedInputBundle, request: ReportRequest) -> CoverageResult:
    """Evaluate the complete requested date × institution grid for the primary source.

    FixedInputReader must have authenticated immutable package/commit evidence.
    For production, require_qualified_manifest with a reviewed-reader receipt is a
    separate mandatory pre-build gate; coverage completeness never substitutes for
    qualification. Synthetic results describe offline fixtures only.

    Both periods use this manifest's bound versions and this request's exact shared
    institution/population/dimension filters. Comparison requires explicit currency
    scope; an observed row's absence cannot establish a comparable currency scope.
    """
    if not isinstance(request, ReportRequest):
        _reject()
    request.__post_init__()
    _verify_members(bundle)
    if bundle.manifest.mode is BuildMode.LOCAL_NONFORMAL:
        # The authenticated local reader establishes durable authority. Local
        # coverage never infers a source from rows or invents a qualification.
        source = "card_order2.v1"
        if any(item.batch_identity.source_resource_id != source for item in bundle.manifest.inputs):
            _reject(SafeCode.SOURCE_UNAVAILABLE)
    elif bundle.manifest.mode is BuildMode.QUALIFIED:
        source = PRIMARY_TRANSACTION_SOURCE
    else:
        sources = {item.batch_identity.source_resource_id for item in bundle.manifest.inputs}
        if len(sources) != 1:
            _reject(SafeCode.SOURCE_UNAVAILABLE)
        source = next(iter(sources))
    current_days = _days(request.window)
    comparison_days = _days(request.comparison_window) if request.comparison_window else ()
    by_unit = {item.selection.batch_identity: item for item in bundle.evidence}
    cells: list[CoverageCell] = []
    for day in sorted(set(current_days + comparison_days)):
        for institution in request.filters.institution_ids:
            unit = BatchIdentity(source, institution, day)
            evidence = by_unit.get(unit)
            if evidence is None:
                cells.append(
                    CoverageCell(
                        unit, None, CapabilityState.UNAVAILABLE, (SafeCode.MISSING_EVIDENCE.value,)
                    )
                )
            else:
                reasons = _quality_reasons(evidence)
                cells.append(
                    CoverageCell(
                        unit,
                        evidence.selection.input_version_id,
                        CapabilityState.DEGRADED if reasons else CapabilityState.AVAILABLE,
                        reasons,
                    )
                )
    current_complete = all(
        cell.state is CapabilityState.AVAILABLE
        for cell in cells
        if cell.batch_identity.business_date in current_days
    )
    continuous = current_complete and len(current_days) > 1
    metric_kinds = {item.kind for item in bundle.manifest.dependencies}
    comparison_complete = (
        request.comparison_window is not None
        and continuous
        and len(comparison_days) == len(current_days)
        and request.comparison_window.end < request.window.start
        and bool(request.filters.currencies)
        and {"metric:consumption.terminal_count", "metric:consumption.terminal_success_rate"}
        <= metric_kinds
        and all(
            cell.state is CapabilityState.AVAILABLE
            for cell in cells
            if cell.batch_identity.business_date in comparison_days
        )
    )
    coverage_reasons = [code for cell in cells for code in cell.reason_codes]
    if not current_complete:
        coverage_reasons.append(SafeCode.COVERAGE_INCOMPLETE.value)
    if len(current_days) == 1:
        coverage_reasons.append(SafeCode.OBSERVATION_INCOMPLETE.value)
    if request.comparison_window is not None and not comparison_complete:
        coverage_reasons.append(SafeCode.COMPARISON_INCOMPLETE.value)
    if bundle.manifest.source_time_state is SourceTimeState.TIMEZONE_UNCONFIRMED:
        coverage_reasons.append(SafeCode.TIMEZONE_UNCONFIRMED.value)
    return CoverageResult(
        tuple(cells),
        current_complete,
        comparison_complete,
        continuous,
        tuple(dict.fromkeys(coverage_reasons)),
    )
