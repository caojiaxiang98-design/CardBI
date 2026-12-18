"""Frozen B001 v2 field/byte inventory. Inert; SQL parity and wiring PENDING.

This is representation/resource metadata, never publication or validation authority.
No v1 bytes, shared schema, serving code or source policy is changed by importing it.
"""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, Mapping

from cardbi.contracts.report_input import SafeCode, _reject

Relation = Literal["dataset", "manifest", "input", "dependency", "bucket", "cell", "member"]
Tag = Literal["S", "H", "C", "E", "U", "B", "D", "T", "M", "N"]
CHUNK_SIZE = 4096
MAX_FRAME_PAYLOAD = 262144
META_ORDER: tuple[Relation, ...] = ("dataset", "manifest", "input", "dependency", "bucket")


@dataclass(frozen=True)
class Field:
    name: str
    tag: Tag
    width: int = 0
    nullable: bool = False
    choices: tuple[str, ...] = ()


SCHEMAS: Mapping[Relation, tuple[Field, ...]] = MappingProxyType(
    {
        "dataset": (
            Field("snapshot_id", "H", 0, False, ()),
            Field("actor_ref", "S", 128, False, ()),
            Field("dataset_version", "E", 0, False, ("cardbi.dashboard-dataset.v1",)),
            Field("scope_sha256", "H", 0, False, ()),
            Field("window_start", "D", 0, False, ()),
            Field("window_end", "D", 0, False, ()),
            Field("comparison_start", "D", 0, True, ()),
            Field("comparison_end", "D", 0, True, ()),
            Field("dataset_sha256", "H", 0, False, ()),
            Field("manifest_sha256", "H", 0, False, ()),
            Field("dependency_sha256", "H", 0, False, ()),
            Field("input_count", "U", 0, False, ()),
            Field("member_count", "U", 0, False, ()),
            Field("cell_count", "U", 0, False, ()),
            Field("cutoff_utc", "T", 0, False, ()),
            Field("source_time_state", "E", 0, False, ("timezone_unconfirmed",)),
            Field(
                "amount_distribution_state", "E", 0, False, ("available", "degraded", "unavailable")
            ),
            Field("created_at_utc", "T", 0, False, ()),
            Field("expires_at_utc", "T", 0, False, ()),
        ),
        "input": (
            Field("snapshot_id", "H", 0, False, ()),
            Field("input_version_id", "H", 0, False, ()),
            Field("source", "E", 0, False, ("card_order2.v1",)),
            Field("institution_id", "S", 128, False, ()),
            Field("business_date", "D", 0, False, ()),
            Field("run_id", "S", 64, False, ()),
            Field("receipt_id", "S", 128, False, ()),
            Field("raw_sha256", "H", 0, False, ()),
            Field("accepted_content_sha256", "H", 0, False, ()),
            Field("member_sha256", "H", 0, False, ()),
            Field("dependency_sha256", "H", 0, False, ()),
            Field("committed_at_utc", "T", 0, False, ()),
            Field("raw_count", "U", 0, False, ()),
            Field("parsed_count", "U", 0, False, ()),
            Field("accepted_count", "U", 0, False, ()),
            Field("duplicate_count", "U", 0, False, ()),
            Field("conflict_count", "U", 0, False, ()),
            Field("quarantined_count", "U", 0, False, ()),
            Field("complete", "B", 0, False, ()),
        ),
        "member": (
            Field("snapshot_id", "H", 0, False, ()),
            Field("input_version_id", "H", 0, False, ()),
            Field("row_version_id", "H", 0, False, ()),
            Field("canonical_digest", "H", 0, False, ()),
            Field("business_date", "D", 0, False, ()),
            Field("institution_id", "S", 128, False, ()),
        ),
        "cell": (
            Field("snapshot_id", "H", 0, False, ()),
            Field("cell_id", "H", 0, False, ()),
            Field("business_date", "D", 0, False, ()),
            Field("source_hour", "U", 0, False, ()),
            Field("institution_id", "S", 128, False, ()),
            Field("payment_channel_id", "S", 128, False, ()),
            Field("owning_channel_id", "S", 128, False, ()),
            Field("merchant_id", "S", 255, False, ()),
            Field("currency", "C", 0, False, ()),
            Field("transaction_type", "S", 128, False, ()),
            Field("card_type", "S", 128, False, ()),
            Field("bin6", "S", 128, False, ()),
            Field("three_ds_tag", "S", 128, False, ()),
            Field("payment_type_id", "S", 128, False, ()),
            Field("response_code", "S", 128, False, ()),
            Field("bucket_label", "S", 255, False, ()),
            Field("bucket_version", "S", 64, False, ()),
            Field("success_count", "U", 0, False, ()),
            Field("failed_count", "U", 0, False, ()),
            Field("attempt_amount", "M", 0, False, ()),
            Field("success_amount", "M", 0, False, ()),
        ),
        "dependency": (
            Field("snapshot_id", "H", 0, False, ()),
            Field("kind", "S", 128, False, ()),
            Field("version", "S", 64, False, ()),
            Field("sha256", "H", 0, False, ()),
        ),
        "bucket": (
            Field("snapshot_id", "H", 0, False, ()),
            Field("currency", "C", 0, False, ()),
            Field("edge_ordinal", "U", 0, False, ()),
            Field("lower_bound", "M", 0, False, ()),
            Field("definition_version", "S", 64, False, ()),
            Field("approval_sha256", "H", 0, False, ()),
        ),
        "manifest": (
            Field("snapshot_id", "H", 0, False, ()),
            Field("contract_version", "E", 0, False, ("cardbi.local-report-input.v1",)),
            Field("mode", "E", 0, False, ("local_nonformal",)),
            Field("cutoff_utc", "T", 0, False, ()),
            Field("source_time_state", "E", 0, False, ("timezone_unconfirmed",)),
            Field("confirmed_source_timezone", "N", 0, True, ()),
            Field("qualification_id", "N", 0, True, ()),
            Field("manifest_sha256", "H", 0, False, ()),
        ),
    }
)

DETACHED = (
    Field("publication_receipt_id", "S", 128, True),
    Field("publication_receipt_sha256", "H", nullable=True),
)
KEYS: Mapping[Relation, tuple[str, ...]] = MappingProxyType(
    {
        "bucket": ("currency", "edge_ordinal"),
        "cell": ("cell_id",),
        "dataset": ("snapshot_id",),
        "dependency": ("kind",),
        "input": ("input_version_id",),
        "manifest": ("snapshot_id",),
        "member": ("input_version_id", "row_version_id"),
    }
)
SERVING: Mapping[Relation, int] = MappingProxyType(
    {
        "bucket": 8192,
        "cell": 100000,
        "dataset": 1,
        "dependency": 32,
        "input": 62,
        "manifest": 1,
        "member": 2000000,
    }
)


def schema_for(relation: Relation) -> tuple[Field, ...]:
    if type(relation) is not str or relation not in SCHEMAS:
        _reject(SafeCode.INVALID_CONTRACT)
    return SCHEMAS[relation]


def payload_bound(field: Field) -> int:
    if field.tag == "S":
        return 4 * field.width  # Unicode scalars, not VARCHAR bytes.
    if field.tag == "E":
        return max(len(choice.encode("ascii")) for choice in field.choices)
    return {"H": 64, "C": 3, "U": 20, "B": 1, "D": 10, "T": 27, "M": 66, "N": 0}[field.tag]


def row_bytes_bound(relation: Relation) -> int:
    fields = schema_for(relation)
    return (
        len(b"cardbi.root-codec.row.v2/")
        + len(relation)
        + 1
        + 17
        + len(str(len(fields)))
        + sum(17 + payload_bound(f) for f in fields)
    )


def chunk_count_bound(relation: Relation) -> int:
    schema_for(relation)
    return (SERVING[relation] + CHUNK_SIZE - 1) // CHUNK_SIZE


def chunk_bytes_bound(relation: Relation) -> int:
    schema_for(relation)
    return (
        len(b"cardbi.root-codec.chunk.v2/")
        + len(relation)
        + 1
        + 2 * (17 + 20)
        + 17
        + 64 * min(CHUNK_SIZE, SERVING[relation])
    )


def root_bytes_bound(relation: Relation) -> int:
    schema_for(relation)
    return (
        len(b"cardbi.root-codec.tree.v2/")
        + len(relation)
        + 1
        + (17 + 64)
        + 3 * (17 + 20)
        + 17
        + chunk_count_bound(relation) * (2 * (17 + 20) + (17 + 64))
    )
