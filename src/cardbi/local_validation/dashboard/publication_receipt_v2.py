"""Inactive B002 pure receipt DATA slice; SQL parity/state authentication pending.

No schema/port/Writer/Reader/archive adoption. Matching roots/fingerprint or a
constructed DTO grants no publication authority. Full state.check, trusted root
recomputation, header rules and exact Writer recovery remain unimplemented here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal, TypedDict

from cardbi.contracts.report_input import SafeCode, _count, _digest, _reject, _text, _utc
from .dataset_contracts import content_digest
from .publication_contracts import DashboardDatasetReceipt

V1_FIELD_NAMES = (
    "snapshot_id",
    "build_id",
    "actor_ref",
    "scope_sha256",
    "expected_generation",
    "generation",
    "lease_generation",
    "owner_sha256",
    "receipt_id",
    "receipt_sha256",
    "dataset_sha256",
    "manifest_sha256",
    "member_sha256",
    "dependency_sha256",
    "input_count",
    "member_count",
    "cell_count",
    "dependency_count",
    "published_at_utc",
)
V2_EXTRA_FIELDS = (
    "receipt_version",
    "cell_root_sha256",
    "member_root_sha256",
    "read_metadata_sha256",
)
V2_FIELD_NAMES = V1_FIELD_NAMES + V2_EXTRA_FIELDS
FINGERPRINT_FIELDS = tuple(n for n in V1_FIELD_NAMES if n != "receipt_sha256") + V2_EXTRA_FIELDS
DIGEST_DOMAIN = "cardbi.dashboard-publication.v2"
ID_DOMAIN = "cardbi.dashboard-publication-id.v2"
SchemaMode = Literal["legacy19", "expanded23"]


class _CommonValues(TypedDict):
    snapshot_id: str
    build_id: str
    actor_ref: str
    scope_sha256: str
    expected_generation: int
    generation: int
    lease_generation: int
    owner_sha256: str
    receipt_id: str
    receipt_sha256: str
    dataset_sha256: str
    manifest_sha256: str
    member_sha256: str
    dependency_sha256: str
    input_count: int
    member_count: int
    cell_count: int
    dependency_count: int
    published_at_utc: datetime


def _time(value: object) -> None:
    try:
        _utc(value)
    except Exception:
        _reject(SafeCode.INVALID_TIME)


def _content(domain: str, value: object) -> str:
    try:
        return content_digest(domain, value)
    except Exception:
        _reject(SafeCode.INVALID_CONTRACT)


def publication_id_v2(build_id: str, snapshot_id: str) -> str:
    _text(build_id, 64)
    _digest(snapshot_id)
    return _content(ID_DOMAIN, (build_id, snapshot_id))


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class DashboardDatasetReceiptV2:
    # Independent sibling, never a V1 subclass or V1 reflective field extension.
    snapshot_id: str
    build_id: str
    actor_ref: str
    scope_sha256: str
    expected_generation: int
    generation: int
    lease_generation: int
    owner_sha256: str
    receipt_id: str
    receipt_sha256: str
    dataset_sha256: str
    manifest_sha256: str
    member_sha256: str
    dependency_sha256: str
    input_count: int
    member_count: int
    cell_count: int
    dependency_count: int
    published_at_utc: datetime
    receipt_version: int
    cell_root_sha256: str
    member_root_sha256: str
    read_metadata_sha256: str

    def __post_init__(self) -> None:
        if self.receipt_sha256 != receipt_digest_v2(self):
            _reject(SafeCode.DIGEST_MISMATCH)

    @property
    def revision(self) -> int:
        return self.generation

    def at_time(self, now: datetime) -> DashboardDatasetReceiptV2:
        self.__post_init__()  # Detect mutation; never repair an altered DTO.
        _time(now)
        pairs = tuple(
            (name, now if name == "published_at_utc" else getattr(self, name))
            for name in FINGERPRINT_FIELDS
        )
        digest = _content(DIGEST_DOMAIN, pairs)
        return replace(self, published_at_utc=now, receipt_sha256=digest)


DatasetReceiptData = DashboardDatasetReceipt | DashboardDatasetReceiptV2


def receipt_digest_v2(receipt: DashboardDatasetReceiptV2) -> str:
    if type(receipt) is not DashboardDatasetReceiptV2:
        _reject(SafeCode.INVALID_CONTRACT)
    # Same original scalar rules; do NOT fabricate a V1 receipt to authenticate V2.
    for name in (
        "snapshot_id",
        "scope_sha256",
        "owner_sha256",
        "receipt_sha256",
        "dataset_sha256",
        "manifest_sha256",
        "member_sha256",
        "dependency_sha256",
        *V2_EXTRA_FIELDS[1:],
    ):
        _digest(getattr(receipt, name))
    for name in (
        "expected_generation",
        "generation",
        "lease_generation",
        "input_count",
        "member_count",
        "cell_count",
        "dependency_count",
    ):
        _count(getattr(receipt, name))
    _text(receipt.build_id, 64)
    _text(receipt.actor_ref, 128)
    _text(receipt.receipt_id, 128)
    _time(receipt.published_at_utc)
    if type(receipt.receipt_version) is not int or receipt.receipt_version != 2:
        _reject(SafeCode.CONFLICTING_VERSION)
    if receipt.generation != receipt.expected_generation + 1:
        _reject(SafeCode.DIGEST_MISMATCH)
    if receipt.receipt_id != publication_id_v2(receipt.build_id, receipt.snapshot_id):
        _reject(SafeCode.DIGEST_MISMATCH)
    return _content(
        DIGEST_DOMAIN, tuple((name, getattr(receipt, name)) for name in FINGERPRINT_FIELDS)
    )


def _string(row: dict[str, object], name: str) -> str:
    value = row[name]
    if type(value) is not str:
        _reject(SafeCode.INVALID_CONTRACT)
    _text(value, 128)  # Bound encoding; constructor retains each field's tighter scalar rule.
    try:
        value.encode("utf-8", "strict")
    except UnicodeError:
        _reject(SafeCode.INVALID_CONTRACT)
    return value


def _integer(row: dict[str, object], name: str) -> int:
    value = row[name]
    if type(value) is not int:
        _reject(SafeCode.INVALID_COUNT)
    return value


def _instant(row: dict[str, object], name: str) -> datetime:
    value = row[name]
    if not isinstance(value, datetime):
        _reject(SafeCode.INVALID_TIME)
    _time(value)
    return value


def _common(row: dict[str, object]) -> _CommonValues:
    return _CommonValues(
        snapshot_id=_string(row, "snapshot_id"),
        build_id=_string(row, "build_id"),
        actor_ref=_string(row, "actor_ref"),
        scope_sha256=_string(row, "scope_sha256"),
        expected_generation=_integer(row, "expected_generation"),
        generation=_integer(row, "generation"),
        lease_generation=_integer(row, "lease_generation"),
        owner_sha256=_string(row, "owner_sha256"),
        receipt_id=_string(row, "receipt_id"),
        receipt_sha256=_string(row, "receipt_sha256"),
        dataset_sha256=_string(row, "dataset_sha256"),
        manifest_sha256=_string(row, "manifest_sha256"),
        member_sha256=_string(row, "member_sha256"),
        dependency_sha256=_string(row, "dependency_sha256"),
        input_count=_integer(row, "input_count"),
        member_count=_integer(row, "member_count"),
        cell_count=_integer(row, "cell_count"),
        dependency_count=_integer(row, "dependency_count"),
        published_at_utc=_instant(row, "published_at_utc"),
    )


def decode_publication_row(row: dict[str, object], *, schema: SchemaMode) -> DatasetReceiptData:
    """Explicit hypothetical schema boundary, not a wire decoder or live adapter.

    Schema mode must come from future qualified server composition. Missing keys
    cannot infer legacy mode. No broad exception catch/fallback to another version.
    """
    if type(schema) is not str or schema not in ("legacy19", "expanded23"):
        _reject(SafeCode.INPUT_MISMATCH)
    names = V1_FIELD_NAMES if schema == "legacy19" else V2_FIELD_NAMES
    if (
        type(row) is not dict
        or len(row) != len(names)
        or any(type(k) is not str for k in row)
        or set(row) != set(names)
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    if schema == "legacy19":
        return DashboardDatasetReceipt(**_common(row))
    extra = tuple(row[name] for name in V2_EXTRA_FIELDS)
    if all(value is None for value in extra):
        return DashboardDatasetReceipt(**_common(row))  # actual unchanged V1 class/19 wire fields
    if any(value is None for value in extra) or type(extra[0]) is not int or extra[0] != 2:
        _reject(SafeCode.CONFLICTING_VERSION)
    return DashboardDatasetReceiptV2(
        **_common(row),
        receipt_version=_integer(row, "receipt_version"),
        cell_root_sha256=_string(row, "cell_root_sha256"),
        member_root_sha256=_string(row, "member_root_sha256"),
        read_metadata_sha256=_string(row, "read_metadata_sha256"),
    )
