"""External approved currency definitions only; no production boundaries.

Edges are lower bounds, intervals [lower, next), with an open final tail.
Values below the first edge are outside the supplied definition and rejected.
The capability/build boundary independently verifies the retained approval
receipt. A hash-shaped string by itself is not a production authorization.
"""

from decimal import Decimal
from hashlib import sha256

from cardbi.contracts.report_input import (
    DependencyVersion,
    SafeCode,
    _canonical,
    _money,
    _reject,
    _wire,
    decimal_text,
)
from cardbi.contracts.report_metrics import BucketDefinition


def _approved(definition: BucketDefinition) -> None:
    if not isinstance(definition, BucketDefinition):
        _reject(SafeCode.BUCKET_UNAPPROVED)
    definition.__post_init__()
    if definition.approval_sha256 == "0" * 64:
        _reject(SafeCode.BUCKET_UNAPPROVED)


def assign_bucket(amount: Decimal, definition: BucketDefinition) -> str:
    _approved(definition)
    _money(amount)
    if amount < definition.edges[0]:
        _reject(SafeCode.INVALID_MONEY)
    for lower, upper in zip(definition.edges, definition.edges[1:]):
        if lower <= amount < upper:
            return f"[{decimal_text(lower, money=True)},{decimal_text(upper, money=True)})"
    return f"[{decimal_text(definition.edges[-1], money=True)},+inf)"


def bucket_dependency(definition: BucketDefinition) -> DependencyVersion:
    _approved(definition)
    digest = sha256(
        _canonical(
            {
                "domain": "cardbi.amount-buckets.v1",
                "interval_policy": "[lower,upper); final [lower,+inf)",
                "definition": _wire(definition),
            }
        )
    ).hexdigest()
    return DependencyVersion("bucket:" + definition.currency, definition.version, digest)
