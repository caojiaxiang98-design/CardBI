"""Capabilities must consume coverage, never manufacture optional source support."""

from dataclasses import replace

import pytest

from cardbi.contracts.report_input import CapabilityState, DependencyVersion, SourceTimeState
from cardbi.contracts.report_models import CapabilityEvidence
from cardbi.reporting.capabilities import evaluate_capabilities
from cardbi.reporting.coverage import evaluate_coverage
from tests.helpers.report_snapshots import digest
from tests.unit.reporting.test_coverage import report_request, synthetic_bundle


def source_evidence() -> CapabilityEvidence:
    fixed = synthetic_bundle(((1, "000109"), (2, "000109")))
    return CapabilityEvidence(
        fixed.manifest.inputs,
        SourceTimeState.TIMEZONE_UNCONFIRMED,
        None,
        (),
        (),
        (),
        (),
        None,
    )


def capabilities(evidence: CapabilityEvidence | None = None):
    fixed = synthetic_bundle(((1, "000109"), (2, "000109")))
    return {
        item.module_id: item
        for item in evaluate_capabilities(
            evaluate_coverage(fixed, report_request()),
            evidence or source_evidence(),
        )
    }


def test_unconfirmed_source_time_is_degraded() -> None:
    modules = capabilities()
    hour = modules["source-hour"]
    assert hour.state is CapabilityState.DEGRADED
    assert "TIMEZONE_UNCONFIRMED" in hour.reason_codes
    assert "confirmed_source_timezone" in hour.required_fields
    assert modules["overview"].state is CapabilityState.AVAILABLE


def test_confirmed_time_still_requires_bound_source_time_version() -> None:
    evidence = replace(
        source_evidence(),
        source_time_state=SourceTimeState.CONFIRMED,
        confirmed_source_timezone="UTC",
        qualification_id="synthetic-q",
    )
    hour = capabilities(evidence)["source-hour"]
    assert hour.state is CapabilityState.DEGRADED
    assert "MISSING_EVIDENCE" in hour.reason_codes
    assert "source_time_version_binding" in hour.required_fields


@pytest.mark.parametrize(
    "module_id",
    (
        "wallet",
        "issuer",
        "country",
        "mada",
        "full-3ds",
        "exact-card",
        "fx",
        "fraud-trace",
        "fraud-events",
        "chargeback-events",
        "cohort-fraud",
        "cohort-chargeback",
        "confirmed-failure-category",
        "currency-amount-buckets",
        "behavior-rules",
    ),
)
def test_no_evidence_modules_are_unavailable(module_id: str) -> None:
    module = capabilities()[module_id]
    assert module.state is CapabilityState.UNAVAILABLE
    assert module.reason_codes and module.required_fields


def test_conditional_unavailability_does_not_disable_core() -> None:
    modules = capabilities()
    for name in (
        "overview",
        "card-payment",
        "card-brand",
        "3ds-tags",
        "merchant",
        "bin6",
        "raw-failure-code",
        "masked-group-observation",
        "conclusions",
    ):
        assert modules[name].state is CapabilityState.AVAILABLE
    assert modules["wallet"].state is CapabilityState.UNAVAILABLE


def test_mapping_names_and_approval_hashes_do_not_prove_field_or_version_binding() -> None:
    evidence = replace(
        source_evidence(),
        mapping_versions=tuple(
            DependencyVersion("mapping:" + name, "synthetic-v1", digest(name))
            for name in ("wallet", "bin", "response", "fx", "3ds")
        ),
        bucket_approval_sha256s=(digest("bucket"),),
        rule_approval_sha256s=(digest("rule"),),
    )
    modules = capabilities(evidence)
    for name in (
        "wallet",
        "issuer",
        "country",
        "mada",
        "full-3ds",
        "fx",
        "confirmed-failure-category",
        "currency-amount-buckets",
        "behavior-rules",
    ):
        assert modules[name].state is CapabilityState.UNAVAILABLE
        assert "MISSING_EVIDENCE" in modules[name].reason_codes


def test_event_selection_alone_cannot_supply_counts_or_cohort_denominators() -> None:
    evidence = source_evidence()
    event = replace(
        evidence.source_inputs[0],
        batch_identity=replace(
            evidence.source_inputs[0].batch_identity,
            source_resource_id="synthetic-event-source",
        ),
    )
    modules = capabilities(replace(evidence, event_inputs=(event,)))
    for name in (
        "fraud-trace",
        "fraud-events",
        "chargeback-events",
        "cohort-fraud",
        "cohort-chargeback",
    ):
        assert modules[name].state is CapabilityState.UNAVAILABLE
        assert "validated_event_coverage" in modules[name].required_fields
    assert modules["overview"].state is CapabilityState.AVAILABLE


def test_missing_source_evidence_cannot_open_core_even_with_qualification_id() -> None:
    modules = capabilities(
        replace(source_evidence(), source_inputs=(), qualification_id="synthetic-q")
    )
    assert modules["overview"].state is CapabilityState.UNAVAILABLE
    assert "MISSING_EVIDENCE" in modules["overview"].reason_codes


def test_mismatched_selected_input_cannot_open_core() -> None:
    evidence = source_evidence()
    changed = replace(evidence.source_inputs[0], input_version_id=digest("different-input"))
    modules = capabilities(replace(evidence, source_inputs=(changed, evidence.source_inputs[1])))
    assert modules["overview"].state is CapabilityState.UNAVAILABLE
    assert "INPUT_MISMATCH" in modules["overview"].reason_codes


def test_extra_source_input_cannot_open_core() -> None:
    evidence = source_evidence()
    extra = synthetic_bundle(((3, "000109"),)).manifest.inputs[0]
    modules = capabilities(
        replace(
            evidence,
            source_inputs=(*evidence.source_inputs, extra),
        )
    )
    assert modules["overview"].state is CapabilityState.UNAVAILABLE
    assert "INPUT_MISMATCH" in modules["overview"].reason_codes


def test_primary_source_requires_qualification_evidence_before_core() -> None:
    from tests.unit.reporting.test_coverage import PRIMARY_SOURCE

    fixed = synthetic_bundle(((1, "000109"), (2, "000109")), source=PRIMARY_SOURCE)
    modules = {
        item.module_id: item
        for item in evaluate_capabilities(
            evaluate_coverage(fixed, report_request()),
            replace(source_evidence(), source_inputs=fixed.manifest.inputs),
        )
    }
    assert modules["overview"].state is CapabilityState.UNAVAILABLE
    assert "UNQUALIFIED_INPUT" in modules["overview"].reason_codes


def test_partial_scope_disables_numeric_core() -> None:
    fixed = synthetic_bundle(((1, "000109"),))
    modules = {
        item.module_id: item
        for item in evaluate_capabilities(
            evaluate_coverage(fixed, report_request()),
            replace(source_evidence(), source_inputs=fixed.manifest.inputs),
        )
    }
    assert modules["overview"].state is CapabilityState.UNAVAILABLE
    assert "COVERAGE_INCOMPLETE" in modules["overview"].reason_codes


def test_one_day_cannot_open_daily_trend_or_period_comparison() -> None:
    fixed = synthetic_bundle(((1, "000109"),))
    modules = {
        item.module_id: item
        for item in evaluate_capabilities(
            evaluate_coverage(fixed, report_request(end=1)),
            replace(source_evidence(), source_inputs=fixed.manifest.inputs),
        )
    }
    assert modules["overview"].state is CapabilityState.AVAILABLE
    assert modules["daily"].state is CapabilityState.UNAVAILABLE
    assert modules["period-comparison"].state is CapabilityState.UNAVAILABLE


def test_only_explicit_eligible_comparison_opens_history() -> None:
    from datetime import date
    from cardbi.contracts.report_input import DateWindow

    fixed = synthetic_bundle(tuple((day, "000109") for day in range(1, 5)))
    request = report_request(3, 4, comparison=DateWindow(date(2020, 1, 1), date(2020, 1, 2)))
    modules = {
        item.module_id: item
        for item in evaluate_capabilities(
            evaluate_coverage(fixed, request),
            replace(source_evidence(), source_inputs=fixed.manifest.inputs),
        )
    }
    assert modules["period-comparison"].state is CapabilityState.AVAILABLE
    assert modules["business-shape"].state is CapabilityState.AVAILABLE


def test_reporting_imports_do_not_load_database_or_source_execution() -> None:
    # This future verification runs only after the explicit execution deferral ends.
    import subprocess
    import sys

    source = """
import importlib.abc
import sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        blocked = ('sqlalchemy', 'pymysql', 'cardbi.persistence', 'cardbi.connector',
                   'cardbi.ingestion', 'cardbi.p0', 'cardbi.operations', 'cardbi.config')
        if any(fullname == p or fullname.startswith(p + '.') for p in blocked):
            raise AssertionError('forbidden reporting dependency')
sys.meta_path.insert(0, Guard())
from cardbi.reporting import evaluate_coverage, evaluate_capabilities, require_qualified_manifest
"""
    result = subprocess.run([sys.executable, "-c", source], capture_output=True, check=False)
    assert result.returncode == 0, "reporting import crossed the pure domain boundary"
