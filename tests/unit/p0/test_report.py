"""Deferred tests for evidence truth, orthogonal states and redacted reports."""

from dataclasses import replace
import json

import pytest

from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.readiness import P0ReadinessCensus, P0ReadinessFindingCode, P0ReadinessReport
from cardbi.p0.report import (
    CampaignState,
    CapabilityState,
    DiscrepancyReason,
    InputState,
    P0CapabilityReport,
    P0Counts,
    P0UnitReport,
    RawState,
    SourceEffect,
    build_report,
    display_state,
    readiness_payload,
)


@pytest.mark.parametrize(
    "source,raw,input_state,campaign,want",
    [
        ("not_attempted", "absent", "absent", "open", "not_attempted"),
        ("attempted", "absent", "absent", "open", "source_attempted"),
        ("attempted", "complete", "absent", "open", "raw_complete"),
        ("attempted", "complete", "failed", "halted", "raw_complete"),
        ("attempted", "complete", "committed", "complete", "input_committed"),
        ("unknown", "absent", "unknown", "unknown", "unresolved"),
        ("failed", "failed", "absent", "halted", "failed"),
        ("failed", "failed", "unknown", "halted", "failed"),
        ("attempted", "absent", "absent", "halted", "source_attempted"),
        ("attempted", "absent", "unknown", "halted", "source_attempted"),
        ("attempted", "complete", "unknown", "halted", "raw_complete"),
    ],
)
def test_display_precedence_preserves_complete_raw(source, raw, input_state, campaign, want):
    assert (
        display_state(
            SourceEffect(source), RawState(raw), InputState(input_state), CampaignState(campaign)
        )
        == want
    )


def unit(ordinal=1, count=0):
    return P0UnitReport(
        ordinal,
        SourceEffect.ATTEMPTED,
        RawState.COMPLETE,
        InputState.COMMITTED,
        CampaignState.COMPLETE,
        P0Counts(count, count, count, count, count, 0, 0, 0),
        raw_identity="a" * 64,
        input_identity="b" * 64,
    )


def test_zero_is_available_only_with_complete_count_evidence():
    report = build_report(build_round3_manifest(), tuple(unit(n) for n in range(1, 15)))
    payload = json.loads(report.to_json_bytes())
    assert payload["totals"]["raw_count"] == {"state": "available", "value": 0}
    absent = build_report(build_round3_manifest(), None)
    assert json.loads(absent.to_json_bytes())["totals"]["raw_count"] == {
        "state": "unavailable",
        "value": None,
    }
    assert absent.campaign_state is CampaignState.UNKNOWN
    assert len(absent.units) == 14


def test_unknown_member_makes_total_unknown_not_partial_zero():
    units = tuple(unit(n, 2) for n in range(1, 15))
    report = build_report(
        build_round3_manifest(), (replace(units[0], counts=P0Counts()), *units[1:])
    )
    assert json.loads(report.to_json_bytes())["totals"]["accepted_count"] == {
        "state": "unknown",
        "value": None,
    }


def test_coverage_separates_confirmed_zero_from_unknown_units():
    unavailable = json.loads(build_report(build_round3_manifest(), None).to_json_bytes())
    assert unavailable["coverage"]["raw_complete_units"] == {
        "confirmed": 0,
        "state": "unavailable",
        "unknown_units": 14,
    }
    assert unavailable["coverage"]["input_committed_units"] == {
        "confirmed": 0,
        "state": "unavailable",
        "unknown_units": 14,
    }
    known_absent = tuple(
        P0UnitReport(
            n,
            SourceEffect.NOT_ATTEMPTED,
            RawState.ABSENT,
            InputState.ABSENT,
            CampaignState.OPEN,
            formal_launch_consumed=False,
            source_attempt_count=0,
            contained_child_launch_count=0,
        )
        for n in range(1, 15)
    )
    coverage = json.loads(build_report(build_round3_manifest(), known_absent).to_json_bytes())[
        "coverage"
    ]
    assert coverage["raw_complete_units"] == {
        "confirmed": 0,
        "state": "available",
        "unknown_units": 0,
    }
    assert coverage["input_committed_units"] == {
        "confirmed": 0,
        "state": "available",
        "unknown_units": 0,
    }


def test_input_failure_does_not_remove_raw_counts_or_identity():
    failed = replace(
        unit(),
        input_state=InputState.FAILED,
        campaign_state=CampaignState.HALTED,
        input_identity=None,
    )
    report = build_report(build_round3_manifest(), (failed,))
    payload = json.loads(report.to_json_bytes())["units"][0]
    assert payload["display_state"] == "raw_complete"
    assert payload["input_state"] == "failed"
    assert payload["raw_identity"] == "a" * 64


def test_probe_failure_masks_legacy_all_zero_census():
    legacy = P0ReadinessReport(
        False,
        "0" * 64,
        "a" * 64,
        (P0ReadinessFindingCode.PROBE_UNAVAILABLE,),
        0,
        P0ReadinessCensus(0, 0, 0, 0, 0, 0),
    )
    payload = readiness_payload(legacy)
    assert payload["capability_state"] == "unavailable"
    assert payload["census"] is None
    assert payload["unit_count"] is None
    assert payload["readiness_sha256"] is None


def test_observed_zero_census_remains_genuine_zero():
    report = P0ReadinessReport(
        False,
        "b" * 64,
        "a" * 64,
        (P0ReadinessFindingCode.APPROVAL_MISSING,),
        14,
        P0ReadinessCensus(14, 0, 0, 0, 0, 0),
    )
    assert readiness_payload(report)["census"]["source_attempts"] == 0


@pytest.mark.parametrize(
    "ordinal,raw,accepted,prior_raw,prior_accepted",
    [
        (1, 37000, 23000, 37069, 23220),
        (2, 14000, 8900, 14052, 8921),
    ],
)
def test_august_observations_are_comparisons_not_acceptance_thresholds(
    ordinal,
    raw,
    accepted,
    prior_raw,
    prior_accepted,
):
    counts = P0Counts(raw, raw, raw, raw, accepted, raw - accepted, 0, 0)
    current = replace(unit(ordinal), counts=counts)
    report = build_report(build_round3_manifest(), (current,))
    comparison = json.loads(report.to_json_bytes())["observations"][ordinal - 1]
    assert comparison["historical_raw"] == prior_raw
    assert comparison["historical_deduplicated"] == prior_accepted
    assert comparison["current_raw"] == raw
    assert comparison["current_accepted"] == accepted
    assert comparison["acceptance_assertion"] is False
    assert report.units[ordinal - 1].input_state is InputState.COMMITTED


def test_closed_discrepancy_reasons_and_no_guessed_causes():
    assert {reason.value for reason in DiscrepancyReason} == {
        "source_change",
        "parameter_mismatch",
        "schema_change",
        "candidate_key_failure",
        "same_key_content_change",
        "incomplete_extraction",
    }
    with pytest.raises(ValueError):
        DiscrepancyReason("issuer_failure")
    counts = P0Counts(2, 3, 2, 2, None, None, None, None)
    current = P0UnitReport(
        1, SourceEffect.ATTEMPTED, RawState.FAILED, InputState.ABSENT, CampaignState.HALTED, counts
    )
    report = build_report(build_round3_manifest(), (current,))
    assert report.units[0].discrepancies == (DiscrepancyReason.INCOMPLETE_EXTRACTION,)


@pytest.mark.parametrize(
    "change",
    [
        {"ordinal": True},
        {"ordinal": 15},
        {"raw_identity": "unsafe/path"},
        {"cli_version": "unsafe\nvalue"},
        {"input_state": InputState.COMMITTED, "raw_state": RawState.ABSENT},
    ],
)
def test_rejects_contradictory_or_sensitive_evidence(change):
    with pytest.raises((TypeError, ValueError)):
        replace(unit(), **change)


def test_report_canonical_rendering_and_scope_are_deterministic():
    manifest = build_round3_manifest()
    forward = build_report(manifest, (unit(1, 2), unit(2, 3)))
    reverse = build_report(manifest, (unit(2, 3), unit(1, 2)))
    assert forward.to_json_bytes() == reverse.to_json_bytes()
    assert forward.to_markdown() == reverse.to_markdown()
    assert "timezone_unconfirmed" in forward.to_markdown()
    assert "success_rate" not in forward.to_markdown()
    assert isinstance(forward, P0CapabilityReport)
    assert forward.capability_state is CapabilityState.DEGRADED
    with pytest.raises(ValueError):
        build_report(manifest, (unit(), unit()))
