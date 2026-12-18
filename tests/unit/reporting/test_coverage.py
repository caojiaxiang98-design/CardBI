"""Synthetic coverage specification; RED/GREEN execution is explicitly deferred."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json

import pytest

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow, InputEvidence
from cardbi.contracts.report_input import (
    BuildMode,
    CapabilityState,
    DateWindow,
    DependencyVersion,
    InputSelection,
    SnapshotContractError,
    canonical_manifest,
)
from cardbi.contracts.report_metrics import ReportFilters, ReportRequest
from cardbi.metrics.calculations import evaluate_metric
from cardbi.reporting.coverage import evaluate_coverage
from tests.helpers.report_snapshots import digest, manifest, persisted_record

PRIMARY_SOURCE = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"


def encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def synthetic_bundle(
    units: tuple[tuple[int, str], ...],
    *,
    source: str = "synthetic-card-order2",
    with_rows: bool = False,
    dependencies: tuple[DependencyVersion, ...] | None = None,
) -> FixedInputBundle:
    selected, evidence, rows = [], [], []
    for day, institution in units:
        label = f"{source}:{day}:{institution}"
        records = ()
        if with_rows:
            candidate, content = digest("key:" + label), digest("content:" + label)
            framed = sha256()
            for part in ("cardbi.card-order2.row-version.v1", candidate, content):
                encoded = part.encode()
                framed.update(len(encoded).to_bytes(8, "big"))
                framed.update(encoded)
            records = (
                replace(
                    persisted_record(),
                    row_version_id=framed.hexdigest(),
                    candidate_key_digest=candidate,
                    canonical_digest=content,
                    source_resource_id=source,
                    institution_id=institution,
                    transaction_time_source_text=f"2020/1/{day} 08:46",
                ),
            )
        chosen = InputSelection(
            BatchIdentity(source, institution, date(2020, 1, day)),
            digest("input:" + label),
            "synthetic-run",
            digest("raw:" + label),
            sha256(encode(sorted(item.canonical_digest for item in records))).hexdigest(),
        )
        selected.append(chosen)
        committed = datetime(2020, 1, day, 16, tzinfo=UTC)
        member = sha256(
            encode(
                {
                    "domain": "cardbi.report-members.v1",
                    "input_version_id": chosen.input_version_id,
                    "row_version_ids": sorted(item.row_version_id for item in records),
                }
            )
        ).hexdigest()
        evidence.append(
            InputEvidence(
                chosen,
                committed,
                len(records),
                len(records),
                len(records),
                0,
                0,
                0,
                member,
                True,
            )
        )
        rows.extend(FixedInputRow(item, chosen, day, committed, committed) for item in records)
    versions = (
        dependencies
        if dependencies is not None
        else (
            DependencyVersion("metric:consumption.terminal_count", "v1", digest("count-version")),
            DependencyVersion(
                "metric:consumption.terminal_success_rate", "v1", digest("rate-version")
            ),
        )
    )
    fixed = manifest(tuple(selected), versions, datetime(2020, 2, 1, tzinfo=UTC))
    return FixedInputBundle(fixed, tuple(evidence), tuple(rows))


def report_request(
    start: int = 1,
    end: int = 2,
    institutions: tuple[str, ...] = ("000109",),
    comparison: DateWindow | None = None,
    currencies: tuple[str, ...] = ("PHP",),
) -> ReportRequest:
    window = DateWindow(date(2020, 1, start), date(2020, 1, end))
    return ReportRequest(
        "synthetic-report",
        window,
        comparison,
        ReportFilters(window, institutions, (), (), (), currencies, (), (), (), ()),
    )


def test_missing_day_is_not_zero() -> None:
    result = evaluate_coverage(synthetic_bundle(((1, "000109"),)), report_request())
    assert len(result.cells) == 2
    assert result.cells[0].state is CapabilityState.AVAILABLE
    assert result.cells[1].input_version_id is None
    assert result.cells[1].state is CapabilityState.UNAVAILABLE
    assert "MISSING_EVIDENCE" in result.cells[1].reason_codes
    assert not result.current_complete and not result.continuous


def test_missing_institution_blocks_full_scope() -> None:
    fixed = synthetic_bundle(((1, "000109"), (2, "000109")))
    result = evaluate_coverage(fixed, report_request(institutions=("000109", "000110")))
    assert len(result.cells) == 4
    assert sum(cell.input_version_id is None for cell in result.cells) == 2
    assert not result.current_complete


def test_complete_zero_is_zero_with_unavailable_ratio() -> None:
    fixed = synthetic_bundle(((1, "000109"), (2, "000109")))
    result = evaluate_coverage(fixed, report_request())
    assert result.current_complete and result.continuous
    assert all(cell.state is CapabilityState.AVAILABLE for cell in result.cells)
    assert evaluate_metric("consumption.terminal_count", ()).value == 0
    rate = evaluate_metric("consumption.terminal_success_rate", ())
    assert rate.value is None and rate.reason_codes == ("ZERO_DENOMINATOR",)


@pytest.mark.parametrize(
    ("change", "reason"),
    (
        ({"raw_count": 1, "parsed_count": 1, "quarantined_count": 1}, "PARTIAL_QUARANTINE"),
        ({"raw_count": 1, "parsed_count": 1, "conflict_count": 1}, "CONFLICTING_VERSION"),
        ({"raw_count": 1, "complete": False}, "COVERAGE_INCOMPLETE"),
        ({"complete": False}, "COVERAGE_INCOMPLETE"),
    ),
)
def test_partial_quality_cannot_become_complete(change: dict[str, object], reason: str) -> None:
    fixed = synthetic_bundle(((1, "000109"), (2, "000109")))
    fixed = replace(fixed, evidence=(replace(fixed.evidence[0], **change), fixed.evidence[1]))
    result = evaluate_coverage(fixed, report_request())
    assert result.cells[0].state is CapabilityState.DEGRADED
    assert reason in result.cells[0].reason_codes
    assert result.cells[1].state is CapabilityState.AVAILABLE
    assert not result.current_complete and not result.continuous


def test_partial_quarantine_needs_explicit_quality_contract() -> None:
    fixed = synthetic_bundle(((1, "000109"),), with_rows=True)
    fixed = replace(
        fixed,
        evidence=(
            replace(
                fixed.evidence[0],
                raw_count=1001,
                parsed_count=1001,
                duplicate_count=999,
                quarantined_count=1,
            ),
        ),
    )
    result = evaluate_coverage(fixed, report_request(end=1))
    assert not result.current_complete
    assert result.cells[0].reason_codes == ("PARTIAL_QUARANTINE",)


def test_exact_duplicates_do_not_make_complete_input_partial() -> None:
    fixed = synthetic_bundle(((1, "000109"),), with_rows=True)
    fixed = replace(
        fixed,
        evidence=(
            replace(
                fixed.evidence[0],
                raw_count=2,
                parsed_count=2,
                duplicate_count=1,
            ),
        ),
    )
    assert evaluate_coverage(fixed, report_request(end=1)).current_complete


def test_commit_before_business_day_end_cannot_prove_complete_zero() -> None:
    fixed = synthetic_bundle(((1, "000109"),))
    fixed = replace(
        fixed,
        evidence=(
            replace(
                fixed.evidence[0],
                committed_at_utc=datetime(2020, 1, 1, 15, 59, tzinfo=UTC),
            ),
        ),
    )
    result = evaluate_coverage(fixed, report_request(end=1))
    assert not result.current_complete
    assert "OBSERVATION_INCOMPLETE" in result.cells[0].reason_codes


def test_cutoff_cannot_precede_arrival() -> None:
    fixed = synthetic_bundle(((1, "000109"),))
    provisional = replace(
        fixed.manifest, cutoff_utc=fixed.evidence[0].committed_at_utc - timedelta(microseconds=1)
    )
    changed = replace(
        provisional, manifest_sha256=sha256(canonical_manifest(provisional)).hexdigest()
    )
    with pytest.raises(SnapshotContractError, match="INVALID_TIME"):
        evaluate_coverage(replace(fixed, manifest=changed), report_request(end=1))


@pytest.mark.parametrize("partial", (False, True))
def test_tampered_empty_member_digest_is_never_zero(partial: bool) -> None:
    fixed = synthetic_bundle(((1, "000109"),))
    fixed = replace(
        fixed,
        evidence=(
            replace(
                fixed.evidence[0],
                member_sha256=digest("tampered"),
                complete=not partial,
            ),
        ),
    )
    with pytest.raises(SnapshotContractError, match="MEMBER_MISMATCH"):
        evaluate_coverage(fixed, report_request(end=1))


def test_incomplete_first_unit_cannot_hide_later_tampered_member() -> None:
    fixed = synthetic_bundle(((1, "000109"), (2, "000109")))
    fixed = replace(
        fixed,
        evidence=(
            replace(fixed.evidence[0], complete=False),
            replace(fixed.evidence[1], member_sha256=digest("later-tamper")),
        ),
    )
    with pytest.raises(SnapshotContractError, match="MEMBER_MISMATCH"):
        evaluate_coverage(fixed, report_request())


def test_missing_immutable_input_evidence_cannot_be_zero() -> None:
    fixed = synthetic_bundle(((1, "000109"),))
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        evaluate_coverage(replace(fixed, evidence=()), report_request(end=1))


@pytest.mark.parametrize(
    ("current", "base", "expected"),
    (
        ((3, 4), (1, 2), True),
        ((3, 4), (1, 1), False),
        ((2, 3), (1, 2), False),
        ((1, 2), (3, 4), False),
        ((2, 2), (1, 1), False),
    ),
)
def test_comparison_requires_aligned_complete_periods(
    current: tuple[int, int],
    base: tuple[int, int],
    expected: bool,
) -> None:
    fixed = synthetic_bundle(tuple((day, "000109") for day in range(1, 5)))
    window = DateWindow(date(2020, 1, base[0]), date(2020, 1, base[1]))
    result = evaluate_coverage(fixed, report_request(*current, comparison=window))
    assert result.current_complete
    assert result.comparison_complete is expected
    if not expected:
        assert "COMPARISON_INCOMPLETE" in result.reason_codes


def test_missing_base_does_not_remove_complete_current() -> None:
    fixed = synthetic_bundle(((3, "000109"), (4, "000109")))
    base = DateWindow(date(2020, 1, 1), date(2020, 1, 2))
    result = evaluate_coverage(fixed, report_request(3, 4, comparison=base))
    assert len(result.cells) == 4
    assert result.current_complete and result.continuous
    assert not result.comparison_complete


@pytest.mark.parametrize("missing", ("currency", "versions"))
def test_comparison_requires_explicit_currency_scope_and_bound_versions(missing: str) -> None:
    fixed = synthetic_bundle(
        tuple((day, "000109") for day in range(1, 5)),
        dependencies=() if missing == "versions" else None,
    )
    base = DateWindow(date(2020, 1, 1), date(2020, 1, 2))
    request = report_request(
        3, 4, comparison=base, currencies=() if missing == "currency" else ("PHP",)
    )
    assert not evaluate_coverage(fixed, request).comparison_complete


def test_one_day_is_observation_only() -> None:
    result = evaluate_coverage(synthetic_bundle(((1, "000109"),)), report_request(end=1))
    assert result.current_complete
    assert not result.continuous and not result.comparison_complete
    assert "OBSERVATION_INCOMPLETE" in result.reason_codes


def test_unsupported_production_source_cannot_supply_requested_primary_grid() -> None:
    fixed = synthetic_bundle(((1, "000109"),), source="synthetic-other-source")
    provisional = replace(fixed.manifest, mode=BuildMode.QUALIFIED, qualification_id="synthetic-q")
    fixed = replace(
        fixed,
        manifest=replace(
            provisional,
            manifest_sha256=sha256(canonical_manifest(provisional)).hexdigest(),
        ),
    )
    result = evaluate_coverage(fixed, report_request(end=1))
    assert result.cells[0].batch_identity.source_resource_id == PRIMARY_SOURCE
    assert result.cells[0].input_version_id is None
    assert not result.current_complete
