"""Local DTOs preserve identity, immutability and exact filter semantics."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime
import inspect

import pytest

from cardbi.contracts.report_input import BuildMode, SnapshotContractError
from cardbi.local_validation import contracts, ports
from cardbi.local_validation.contracts import (
    LocalCleanupProof,
    LocalLaunchKey,
    LocalMerchantKey,
    LocalReportSpec,
    LocalRetryReason,
    LocalReuseKey,
)
from cardbi.local_validation.policy import matches_local_filters
from tests.helpers.local_validation import AUB, NOW, SWIFTPASS, WINDOW, dimensions, filters
from tests.helpers.local_validation import source_evidence


def spec() -> LocalReportSpec:
    return LocalReportSpec(WINDOW, None, (SWIFTPASS, AUB, AUB), filters())


def test_filters_are_or_within_and_across_dimensions() -> None:
    selected = replace(
        filters(),
        payment_channel_ids=("0001", "0009"),
        owning_channel_ids=("0002",),
        currencies=("USD", "HKD"),
        card_types=("synthetic-card",),
        payment_type_ids=("0004",),
        three_ds_tags=("unknown",),
    )
    value = replace(spec(), filters=selected)
    assert matches_local_filters(dimensions(), value)
    assert matches_local_filters(
        replace(dimensions(), payment_channel_id="0009", currency="HKD"), value
    )
    for field, bad in (
        ("payment_channel_id", "other"),
        ("owning_channel_id", "other"),
        ("currency", "PHP"),
        ("card_type", "other"),
        ("payment_type_id", "other"),
        ("three_ds_tag", "other"),
        ("institution_id", "other"),
    ):
        assert not matches_local_filters(replace(dimensions(), **{field: bad}), value)
    assert matches_local_filters(replace(dimensions(), card_type="unknown"), spec())
    assert not matches_local_filters(
        dimensions(), replace(spec(), filters=replace(filters(), card_types=("unknown",)))
    )


def test_merchant_key_includes_institution() -> None:
    value = replace(spec(), merchant_keys=(LocalMerchantKey(AUB, "0003"),))
    assert matches_local_filters(dimensions(), value)
    assert not matches_local_filters(replace(dimensions(), institution_id=SWIFTPASS), value)
    with pytest.raises(SnapshotContractError):
        replace(value, filters=replace(filters(), merchant_ids=("0003",)))
    with pytest.raises(SnapshotContractError):
        replace(spec(), filters=replace(filters(), merchant_ids=("0003",)))
    with pytest.raises(SnapshotContractError):
        LocalMerchantKey(AUB, "unknown")


def test_missing_merchant_is_not_an_entity_in_selected_merchants() -> None:
    value = replace(spec(), merchant_keys=(LocalMerchantKey(AUB, "0003"),))
    assert not matches_local_filters(replace(dimensions(), merchant_id="unknown"), value)


def test_both_windows_use_same_filters_and_exclude_outside_dates() -> None:
    from datetime import date

    from cardbi.contracts.report_input import DateWindow

    value = replace(
        spec(),
        comparison_window=DateWindow(date(2026, 10, 15), date(2026, 10, 16)),
        filters=replace(filters(), currencies=("USD",)),
    )
    assert matches_local_filters(replace(dimensions(), business_date=date(2026, 10, 15)), value)
    assert not matches_local_filters(
        replace(dimensions(), business_date=date(2026, 10, 15), currency="HKD"), value
    )
    assert not matches_local_filters(replace(dimensions(), business_date=date(2026, 10, 14)), value)


def test_local_scope_cannot_disagree_with_core_filters() -> None:
    with pytest.raises(SnapshotContractError):
        replace(spec(), institution_ids=(AUB,))
    with pytest.raises(SnapshotContractError):
        replace(spec(), merchant_keys=(LocalMerchantKey("other", "0003"),))


def test_local_contracts_are_frozen_and_reject_mutable_members() -> None:
    value = spec()
    assert value.institution_ids == (AUB, SWIFTPASS)
    with pytest.raises(FrozenInstanceError):
        value.institution_ids = ()  # type: ignore[misc]
    with pytest.raises(SnapshotContractError):
        replace(value, merchant_keys=[])  # type: ignore[arg-type]
    with pytest.raises(SnapshotContractError):
        replace(value, merchant_keys=("0003",))  # type: ignore[arg-type]


def test_launch_identity_does_not_change_with_reuse_binding() -> None:
    key = LocalLaunchKey(BuildMode.LOCAL_NONFORMAL, "card_order2.v1", AUB, WINDOW.start)
    first = LocalReuseKey(key, "synthetic-binding-1", "a" * 64, "b" * 64, "parser-v1", "dedup-v1")
    second = replace(first, binding_generation="synthetic-binding-2", artifact_sha256="c" * 64)
    assert first != second
    assert first.launch_key == second.launch_key == key
    with pytest.raises(SnapshotContractError):
        replace(key, mode=BuildMode.SYNTHETIC)


def test_cleanup_proof_preserves_unknown_remote_effect_and_requires_utc() -> None:
    proof = LocalCleanupProof("synthetic-attempt", NOW, 0, True, True, "a" * 64)
    assert proof.remote_effect_unknown is True
    with pytest.raises(SnapshotContractError):
        replace(proof, checked_at_utc=datetime(2026, 10, 19))
    with pytest.raises(SnapshotContractError):
        replace(proof, active_process_count=-1)


def test_cleanup_proof_preserves_unknown_native_process_count() -> None:
    proof = LocalCleanupProof("synthetic-attempt", NOW, None, False, True, "a" * 64)
    assert proof.active_process_count is None


def test_process_exit_code_can_be_signed_without_inventing_counts() -> None:
    evidence = replace(source_evidence(), exit_code=-9)
    assert evidence.exit_code == -9
    assert evidence.authoritative_count is None
    assert evidence.raw_size_bytes is None
    with pytest.raises(SnapshotContractError):
        replace(evidence, authoritative_count=-1)
    with pytest.raises(SnapshotContractError):
        replace(evidence, exit_code=True)


def test_merchant_identifier_is_preserved_as_opaque_source_text() -> None:
    key = LocalMerchantKey(AUB, "0003/branch")
    assert key.merchant_id == "0003/branch"
    value = replace(spec(), merchant_keys=(key,))
    assert matches_local_filters(replace(dimensions(), merchant_id="0003/branch"), value)


def test_retry_reason_is_closed_without_arbitrary_text() -> None:
    assert {value.value for value in LocalRetryReason} == {
        "ACCOUNT_CONFIRMED",
        "TIMEOUT_POLICY_CHANGED",
        "OPERATOR_REVIEWED",
    }
    with pytest.raises(ValueError):
        LocalRetryReason("synthetic-secret-body")


def test_required_protocols_have_explicit_signatures() -> None:
    expected = {
        ports.LocalJobRepository: {
            "save_plan": ("plan",),
            "confirm_plan": ("plan_id", "digest", "actor", "idempotency_key"),
            "claim": ("worker_id", "now"),
            "heartbeat": ("job_id", "owner_token", "now"),
            "reserve_launch": ("attempt_id", "owner_token"),
            "record_launch": ("attempt_id", "owner_token", "event"),
            "reconcile_attempt": ("attempt_id", "proof", "actor"),
            "request_cancel": ("job_id", "actor"),
            "inspect_job": ("job_id", "actor"),
            "transition": ("job_id", "owner_token", "change"),
        },
        ports.LocalInputRepository: {
            "commit": ("batch",),
            "read_fixed": ("receipts",),
            "dimension_options": ("scope", "actor"),
        },
        ports.LocalSnapshotRepository: {
            "resolve": ("snapshot_id", "actor"),
            "publish": ("envelope", "expected_revision"),
        },
        ports.LocalSourceRunner: {"run": ("attempt", "context")},
    }
    for port, methods in expected.items():
        for name, parameters in methods.items():
            assert tuple(inspect.signature(getattr(port, name)).parameters) == ("self", *parameters)
    for name in (
        "LocalPlan",
        "LocalJob",
        "LocalUnit",
        "LocalAttempt",
        "LocalInputReceipt",
        "LocalSourceEvidence",
        "LocalReportEnvelope",
        "LocalValidatedBatch",
        "LocalLaunchEvent",
        "LocalTransition",
        "LocalRunContext",
        "LocalDimensionScope",
        "LocalDimensionOptions",
        "LocalPublicationReceipt",
    ):
        assert getattr(contracts, name).__dataclass_params__.frozen
