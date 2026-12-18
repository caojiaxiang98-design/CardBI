"""Policy rejects unsafe scope before any source capability is involved."""

from dataclasses import FrozenInstanceError, replace
from datetime import date

import pytest

from cardbi.contracts.access import ApplicationRole
from cardbi.contracts.report_input import BuildMode, DateWindow, SnapshotContractError
from cardbi.local_validation.contracts import LocalReportSpec
from cardbi.local_validation.policy import LocalPolicy, validate_report_spec
from tests.helpers.local_validation import AUB, SWIFTPASS, TODAY, WINDOW, filters, principal


def spec(window: DateWindow = WINDOW) -> LocalReportSpec:
    return LocalReportSpec(window, None, (AUB, SWIFTPASS), filters(window))


def test_policy_is_fixed_local() -> None:
    policy = LocalPolicy()
    assert policy.account_key == "cardbi-v220"
    assert policy.mode is BuildMode.LOCAL_NONFORMAL
    assert policy.formal_enabled is False
    assert (policy.listen_host, policy.listen_port) == ("127.0.0.1", 8091)
    assert policy.source == "card_order2.v1"
    assert policy.limit == 0
    assert policy.source_concurrency == 1
    assert policy.launch_budget_per_confirmation == 1
    assert policy.automatic_source_retries == 0
    assert (policy.timeout_seconds, policy.heartbeat_seconds, policy.lease_seconds) == (1800, 5, 30)
    assert (policy.preview_ttl_seconds, policy.queue_limit) == (600, 20)
    assert (policy.max_source_bytes, policy.max_storage_bytes, policy.max_html_bytes) == (
        268435456,
        10737418240,
        20971520,
    )
    assert (policy.data_retention_days, policy.metadata_retention_days) == (30, 180)
    assert policy.preserve_launch_tombstones is True
    assert policy.source_timezone == "Asia/Shanghai"
    with pytest.raises(FrozenInstanceError):
        policy.formal_enabled = True  # type: ignore[misc]
    for field, value in (("account_key", "default"), ("limit", 1), ("formal_enabled", True)):
        with pytest.raises(TypeError):
            LocalPolicy(**{field: value})  # type: ignore[arg-type]


@pytest.mark.parametrize("timeout", [59, 3601, True, 60.0])
def test_timeout_is_server_bounded(timeout: object) -> None:
    with pytest.raises(SnapshotContractError):
        LocalPolicy(timeout_seconds=timeout)  # type: ignore[arg-type]


@pytest.mark.parametrize("timeout", [60, 1800, 3600])
def test_timeout_accepts_inclusive_server_bounds(timeout: int) -> None:
    assert LocalPolicy(timeout_seconds=timeout).timeout_seconds == timeout


@pytest.mark.parametrize(
    "window",
    [
        DateWindow(date(2026, 10, 11), date(2026, 10, 18)),
        DateWindow(TODAY, TODAY),
        DateWindow(date(2026, 10, 20), date(2026, 10, 20)),
        DateWindow(date(2026, 8, 1), date(2026, 8, 1)),
        DateWindow(date(2026, 8, 7), date(2026, 8, 8)),
        DateWindow(date(2026, 7, 31), date(2026, 8, 1)),
    ],
)
def test_scope_bounds_and_frozen_days(window: DateWindow) -> None:
    with pytest.raises(SnapshotContractError):
        validate_report_spec(spec(window), principal(), LocalPolicy(), TODAY)


def test_seven_days_fourteen_units_are_accepted_in_stable_order() -> None:
    window = DateWindow(date(2026, 10, 12), date(2026, 10, 18))
    value = validate_report_spec(spec(window), principal(), LocalPolicy(), TODAY)
    assert len(value.launch_keys) == 14
    assert [(k.business_date, k.institution_id) for k in value.launch_keys[:3]] == [
        (date(2026, 10, 12), AUB),
        (date(2026, 10, 12), SWIFTPASS),
        (date(2026, 10, 13), AUB),
    ]


def test_comparison_union_is_bounded_and_equal_earlier_nonoverlapping() -> None:
    current = spec()
    valid = replace(current, comparison_window=DateWindow(date(2026, 10, 15), date(2026, 10, 16)))
    assert validate_report_spec(valid, principal(), LocalPolicy(), TODAY) == valid
    for comparison in (
        DateWindow(date(2026, 10, 16), date(2026, 10, 17)),
        DateWindow(date(2026, 10, 18), date(2026, 10, 19)),
        DateWindow(date(2026, 10, 15), date(2026, 10, 15)),
        DateWindow(date(2026, 8, 6), date(2026, 8, 7)),
    ):
        with pytest.raises(SnapshotContractError):
            validate_report_spec(
                replace(current, comparison_window=comparison), principal(), LocalPolicy(), TODAY
            )
    long = spec(DateWindow(date(2026, 10, 15), date(2026, 10, 18)))
    with pytest.raises(SnapshotContractError):
        validate_report_spec(
            replace(long, comparison_window=DateWindow(date(2026, 10, 11), date(2026, 10, 14))),
            principal(),
            LocalPolicy(),
            TODAY,
        )


def test_unknown_and_unauthorized_institutions_and_nonadmin_are_rejected() -> None:
    for actor, institutions in (
        (principal(), ("synthetic-unknown",)),
        (replace(principal(), institution_ids=(AUB,)), (SWIFTPASS,)),
        (replace(principal(), role=ApplicationRole.ANALYST), (AUB,)),
    ):
        value = replace(
            spec(),
            institution_ids=institutions,
            filters=replace(filters(), institution_ids=institutions),
        )
        with pytest.raises(SnapshotContractError):
            validate_report_spec(value, actor, LocalPolicy(), TODAY)


@pytest.mark.parametrize(
    "name",
    [
        "profile",
        "limit",
        "account",
        "account_key",
        "timeout",
        "timeout_seconds",
        "mode",
        "executable",
        "path",
    ],
)
def test_report_spec_cannot_override_execution_policy(name: str) -> None:
    with pytest.raises(TypeError):
        LocalReportSpec(WINDOW, None, (AUB, SWIFTPASS), filters(), **{name: "synthetic"})  # type: ignore[arg-type]


def test_transaction_status_and_transaction_type_filters_are_not_exposed() -> None:
    with pytest.raises(SnapshotContractError):
        validate_report_spec(
            replace(spec(), filters=replace(filters(), transaction_types=("消费",))),
            principal(),
            LocalPolicy(),
            TODAY,
        )
