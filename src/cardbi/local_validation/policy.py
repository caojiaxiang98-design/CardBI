"""Pure server policy checks and composite merchant filter matching."""

from datetime import date

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_facts import FactDimensions
from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from cardbi.local_validation.contracts import LocalPolicy, LocalReportSpec


def validate_report_spec(
    spec: LocalReportSpec, principal: Principal, policy: LocalPolicy, today: date
) -> LocalReportSpec:
    """Validate scope only; option availability is checked against fixed local inputs."""
    if (
        not isinstance(spec, LocalReportSpec)
        or not isinstance(principal, Principal)
        or not isinstance(policy, LocalPolicy)
        or type(today) is not date
    ):
        raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
    spec.__post_init__()
    principal.__post_init__()
    policy.__post_init__()
    if (
        principal.role is not ApplicationRole.ADMINISTRATOR
        or not set(spec.institution_ids) <= set(principal.institution_ids)
        or not set(spec.institution_ids) <= set(policy.institution_ids)
    ):
        raise SnapshotContractError(SafeCode.UNAUTHORIZED)
    if spec.filters.transaction_types:
        raise SnapshotContractError(SafeCode.UNKNOWN_DIMENSION)
    current, comparison = spec.window, spec.comparison_window
    if comparison is not None and (
        comparison.end >= current.start
        or comparison.end - comparison.start != current.end - current.start
    ):
        raise SnapshotContractError(SafeCode.INVALID_WINDOW)
    for window in (current, comparison):
        if window is None:
            continue
        if window.end >= today or (
            window.start <= policy.frozen_window.end and window.end >= policy.frozen_window.start
        ):
            raise SnapshotContractError(SafeCode.INVALID_WINDOW)
    keys = spec.launch_keys
    if len({key.business_date for key in keys}) > policy.max_days or len(keys) > policy.max_units:
        raise SnapshotContractError(SafeCode.LIMIT_EXCEEDED)
    return spec


def matches_local_filters(dimensions: FactDimensions, spec: LocalReportSpec) -> bool:
    """Same selection for both windows; OR within a dimension and AND across them."""
    if not isinstance(dimensions, FactDimensions) or not isinstance(spec, LocalReportSpec):
        raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
    dimensions.__post_init__()
    spec.__post_init__()
    in_window = any(
        window is not None and window.start <= dimensions.business_date <= window.end
        for window in (spec.window, spec.comparison_window)
    )
    if not in_window or dimensions.institution_id not in spec.institution_ids:
        return False
    if spec.merchant_keys and not any(
        key.institution_id == dimensions.institution_id
        and key.merchant_id == dimensions.merchant_id
        for key in spec.merchant_keys
    ):
        return False
    return all(
        not selected or observed in selected
        for selected, observed in (
            (spec.filters.payment_channel_ids, dimensions.payment_channel_id),
            (spec.filters.owning_channel_ids, dimensions.owning_channel_id),
            (spec.filters.currencies, dimensions.currency),
            (spec.filters.card_types, dimensions.card_type),
            (spec.filters.payment_type_ids, dimensions.payment_type_id),
            (spec.filters.three_ds_tags, dimensions.three_ds_tag),
        )
    )


__all__ = ["LocalPolicy", "validate_report_spec", "matches_local_filters"]
