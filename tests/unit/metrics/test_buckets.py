"""Only synthetic externally approved boundaries, never production bucket values."""

from decimal import Decimal

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.metrics.buckets import assign_bucket, bucket_dependency
from tests.helpers.report_snapshots import digest


def approved(currency: str = "PHP") -> BucketDefinition:
    return BucketDefinition(
        currency,
        "synthetic-buckets-v1",
        (Decimal("0.00"), Decimal("0.17"), Decimal("0.43")),
        digest("synthetic-bucket-approval"),
    )


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ("0.00", "[0.00,0.17)"),
        ("0.16", "[0.00,0.17)"),
        ("0.17", "[0.17,0.43)"),
        ("0.42", "[0.17,0.43)"),
        ("0.43", "[0.43,+inf)"),
        ("9.99", "[0.43,+inf)"),
    ],
)
def test_approved_currency_bucket_boundaries(amount: str, expected: str) -> None:
    assert assign_bucket(Decimal(amount), approved()) == expected


def test_currency_approval_is_bound_in_dependency() -> None:
    php = bucket_dependency(approved())
    usd = bucket_dependency(approved("USD"))
    assert php.kind == "bucket:PHP"
    assert usd.kind == "bucket:USD"
    assert php.sha256 != usd.sha256


@pytest.mark.parametrize(
    "edges", [(), (Decimal("0.17"), Decimal("0.17")), (Decimal("0.43"), Decimal("0.17"))]
)
def test_missing_or_overlapping_edges_rejected(edges: tuple[Decimal, ...]) -> None:
    with pytest.raises(SnapshotContractError):
        BucketDefinition("PHP", "synthetic", edges, digest("approval"))


def test_unapproved_missing_and_out_of_scope_definition_rejected() -> None:
    with pytest.raises(SnapshotContractError):
        BucketDefinition("PHP", "synthetic", (Decimal("0.00"),), "")
    with pytest.raises(SnapshotContractError, match="BUCKET_UNAPPROVED"):
        assign_bucket(Decimal("0.00"), None)  # type: ignore[arg-type]
    with pytest.raises(SnapshotContractError, match="BUCKET_UNAPPROVED"):
        assign_bucket(
            Decimal("0.00"), BucketDefinition("PHP", "synthetic", (Decimal("0.00"),), "0" * 64)
        )
    with pytest.raises(SnapshotContractError, match="INVALID_MONEY"):
        assign_bucket(Decimal("-0.01"), approved())
    with pytest.raises(SnapshotContractError, match="INVALID_MONEY"):
        assign_bucket(Decimal("0.001"), approved())
