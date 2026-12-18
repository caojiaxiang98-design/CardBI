"""Project coverage into module states without guessing optional evidence contracts."""

from cardbi.contracts.report_input import (
    BuildMode,
    CapabilityState,
    SafeCode,
    SourceTimeState,
    _reject,
)
from cardbi.contracts.report_models import CapabilityEvidence, CoverageResult, ModuleCapability
from cardbi.reporting.qualification import PRIMARY_TRANSACTION_SOURCE


def _core_reasons(
    coverage: CoverageResult, evidence: CapabilityEvidence, mode: BuildMode
) -> tuple[str, ...]:
    reasons: list[str] = []
    if not coverage.current_complete:
        reasons.append(SafeCode.COVERAGE_INCOMPLETE.value)
    if not evidence.source_inputs:
        reasons.append(SafeCode.MISSING_EVIDENCE.value)
    selected = {(item.batch_identity, item.input_version_id) for item in evidence.source_inputs}
    covered = {
        (cell.batch_identity, cell.input_version_id)
        for cell in coverage.cells
        if cell.input_version_id is not None
    }
    # Capability evidence is the report's exact selected source scope. A superset
    # can hide an unrelated/unqualified input just as a subset can omit a unit.
    # Full run/RAW/content tuple matching remains require_qualified_manifest's gate.
    if selected != covered:
        reasons.append(SafeCode.INPUT_MISMATCH.value)
    if mode is BuildMode.LOCAL_NONFORMAL:
        if any(
            item.batch_identity.source_resource_id != "card_order2.v1"
            for item in evidence.source_inputs
        ):
            reasons.append(SafeCode.SOURCE_UNAVAILABLE.value)
        if (
            evidence.qualification_id is not None
            or evidence.source_time_state is not SourceTimeState.TIMEZONE_UNCONFIRMED
        ):
            reasons.append(SafeCode.UNQUALIFIED_INPUT.value)
    elif (
        any(
            item.batch_identity.source_resource_id == PRIMARY_TRANSACTION_SOURCE
            for item in evidence.source_inputs
        )
        and evidence.qualification_id is None
    ):
        reasons.append(SafeCode.UNQUALIFIED_INPUT.value)
    return tuple(reasons)


def evaluate_capabilities(
    coverage: CoverageResult,
    evidence: CapabilityEvidence,
    *,
    mode: BuildMode = BuildMode.QUALIFIED,
) -> tuple[ModuleCapability, ...]:
    """Keep core scope, source-time limits and conditional evidence gates independent.

    Inputs must come from the same validated bundle/manifest and reviewed
    qualification boundary. CoverageCell retains only unit/input ID, so run/RAW
    digest matching is enforced by require_qualified_manifest, not inferred here.

    The frozen evidence DTO cannot bind dictionary scope/fields, currency bucket
    definitions, rule definitions, source-time versions, or validated event/case
    coverage/linkage to a manifest. Version names, arbitrary approval hashes and
    event selections alone therefore cannot open those modules. No parallel DTO,
    mapping dictionary, threshold, or source-support extension is introduced.
    """
    if not isinstance(coverage, CoverageResult) or not isinstance(evidence, CapabilityEvidence):
        _reject()
    coverage.__post_init__()
    evidence.__post_init__()
    if not isinstance(mode, BuildMode):
        _reject()
    reasons = _core_reasons(coverage, evidence, mode)
    state = CapabilityState.UNAVAILABLE if reasons else CapabilityState.AVAILABLE
    fields: tuple[str, ...] = (
        ("complete_requested_scope", "exact_source_inputs", "reviewed_qualification")
        if reasons
        else ()
    )
    modules = [
        ModuleCapability(name, state, reasons, fields)
        for name in (
            "overview",
            "card-payment",
            "card-brand",
            "3ds-tags",
            "merchant",
            "bin6",
            "masked-group-observation",
            "raw-failure-code",
            "conclusions",
        )
    ]
    for name, eligible, reason, conditional_required in (
        (
            "daily",
            coverage.continuous,
            SafeCode.OBSERVATION_INCOMPLETE,
            ("continuous_complete_days",),
        ),
        (
            "period-comparison",
            coverage.comparison_complete and coverage.continuous,
            SafeCode.COMPARISON_INCOMPLETE,
            ("aligned_comparison_window", "comparable_scope", "bound_metric_versions"),
        ),
        (
            "business-shape",
            coverage.comparison_complete and coverage.continuous,
            SafeCode.COMPARISON_INCOMPLETE,
            ("aligned_comparison_window", "comparable_scope", "bound_metric_versions"),
        ),
    ):
        modules.append(
            ModuleCapability(
                name,
                state if eligible else CapabilityState.UNAVAILABLE,
                reasons if eligible else tuple(dict.fromkeys((*reasons, reason.value))),
                fields if eligible else tuple(dict.fromkeys((*fields, *conditional_required))),
            )
        )
    if reasons:
        modules.append(
            ModuleCapability("source-hour", CapabilityState.UNAVAILABLE, reasons, fields)
        )
    elif evidence.source_time_state is SourceTimeState.TIMEZONE_UNCONFIRMED:
        modules.append(
            ModuleCapability(
                "source-hour",
                CapabilityState.DEGRADED,
                (SafeCode.TIMEZONE_UNCONFIRMED.value,),
                ("confirmed_source_timezone", "source_time_version_binding"),
            )
        )
    else:
        modules.append(
            ModuleCapability(
                "source-hour",
                CapabilityState.DEGRADED,
                (SafeCode.MISSING_EVIDENCE.value,),
                ("source_time_version_binding",),
            )
        )
    # These are required evidence descriptions, not new supported mappings or sources.
    for name, reason, unavailable_required in (
        (
            "wallet",
            SafeCode.SOURCE_UNAVAILABLE,
            ("explicit_wallet_field", "validated_wallet_coverage", "mapping_manifest_binding"),
        ),
        (
            "issuer",
            SafeCode.MAPPING_UNAVAILABLE,
            (
                "approved_bin_mapping",
                "issuer_field",
                "mapping_match_unknown_rates",
                "mapping_manifest_binding",
            ),
        ),
        (
            "country",
            SafeCode.MAPPING_UNAVAILABLE,
            (
                "approved_bin_mapping",
                "country_field",
                "mapping_match_unknown_rates",
                "mapping_manifest_binding",
            ),
        ),
        (
            "mada",
            SafeCode.MAPPING_UNAVAILABLE,
            (
                "approved_card_product_mapping",
                "mapping_match_unknown_rates",
                "mapping_manifest_binding",
            ),
        ),
        (
            "full-3ds",
            SafeCode.SOURCE_UNAVAILABLE,
            (
                "authentication_stage",
                "challenge_outcome",
                "validated_3ds_coverage",
                "source_version_binding",
            ),
        ),
        (
            "exact-card",
            SafeCode.SOURCE_UNAVAILABLE,
            ("stable_irreversible_card_token", "validated_cross_channel_identity"),
        ),
        (
            "fx",
            SafeCode.MAPPING_UNAVAILABLE,
            ("approved_dated_fx_rates", "currency_pair_coverage", "mapping_manifest_binding"),
        ),
        (
            "confirmed-failure-category",
            SafeCode.MAPPING_UNAVAILABLE,
            (
                "approved_response_dictionary",
                "institution_channel_brand_scope",
                "dictionary_manifest_binding",
            ),
        ),
        (
            "currency-amount-buckets",
            SafeCode.BUCKET_UNAPPROVED,
            ("approved_currency_bucket_definition", "bucket_version_binding", "currency_coverage"),
        ),
        (
            "behavior-rules",
            SafeCode.RULE_UNAPPROVED,
            ("approved_behavior_rule_definition", "rule_version_binding"),
        ),
    ):
        modules.append(
            ModuleCapability(
                name,
                CapabilityState.UNAVAILABLE,
                (reason.value, SafeCode.MISSING_EVIDENCE.value),
                unavailable_required,
            )
        )
    for name in (
        "fraud-events",
        "chargeback-events",
        "fraud-trace",
        "cohort-fraud",
        "cohort-chargeback",
    ):
        event_required: tuple[str, ...] = (
            "validated_event_coverage",
            "verified_case_key",
            "event_dedup_version",
            "event_observation_cutoff",
            "event_manifest_binding",
        )
        if name in ("fraud-trace", "cohort-fraud", "cohort-chargeback"):
            event_required += (
                "original_transaction_key",
                "validated_event_linkage",
                "cohort_definition",
            )
        if name == "fraud-trace":
            event_required += ("stable_irreversible_card_token",)
        if name in ("fraud-events", "fraud-trace", "cohort-fraud"):
            event_required += ("fraud_label_source", "fraud_label_time", "fraud_label_version")
        modules.append(
            ModuleCapability(
                name,
                CapabilityState.UNAVAILABLE,
                (SafeCode.EVENT_UNAVAILABLE.value, SafeCode.MISSING_EVIDENCE.value),
                event_required,
            )
        )
    return tuple(modules)
