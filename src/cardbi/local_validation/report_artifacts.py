"""Required protected-artifact seam and versioned, immutable publication proofs.

No filesystem implementation or ACL provisioning here. The injected provider
must create server-keyed immutable objects and keep identity/hash/size/ACL valid
through context exit. Staging a file confers NO publication authority.
"""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import re
from typing import Protocol

from cardbi.contracts.report_input import (
    SafeCode,
    SnapshotContractError,
    _canonical,
    _count,
    _digest,
    _reject,
    _text,
    _utc,
    _wire,
)
from cardbi.local_validation.contracts import LocalPolicy, LocalPublicationReceipt

PROOF_VERSION = "cardbi.local-publication-receipt.v1"
HTML_KIND = "report-html"
RECEIPT_KIND = "publication-receipt"
DASHBOARD_HTML_KIND = "dashboard-html"
DASHBOARD_RECEIPT_KIND = "dashboard-archive-receipt"
MAX_ARTIFACT_BYTES = LocalPolicy().max_html_bytes


@dataclass(frozen=True, slots=True, repr=False)
class LocalReportArtifactMetadata:
    artifact_id: str
    kind: str
    owner_ref: str
    snapshot_id: str
    object_key: str
    content_sha256: str
    size_bytes: int
    created_at_utc: datetime
    expires_at_utc: datetime

    def __post_init__(self) -> None:
        for value in (self.artifact_id, self.snapshot_id, self.content_sha256):
            _digest(value)
        _text(self.owner_ref, 128)
        if self.kind not in (HTML_KIND, RECEIPT_KIND, DASHBOARD_HTML_KIND, DASHBOARD_RECEIPT_KIND):
            _reject()
        # Opaque server-generated keys, NEVER filesystem paths or URLs.
        if (
            type(self.object_key) is not str
            or re.fullmatch(r"[A-Za-z0-9_-]{1,255}", self.object_key) is None
        ):
            _reject(SafeCode.INVALID_ID)
        _count(self.size_bytes, 1)
        if self.size_bytes > MAX_ARTIFACT_BYTES:
            _reject(SafeCode.LIMIT_EXCEEDED)
        _utc(self.created_at_utc)
        _utc(self.expires_at_utc)
        if self.expires_at_utc <= self.created_at_utc:
            _reject(SafeCode.INVALID_TIME)


class HeldLocalReportArtifact(Protocol):
    @property
    def metadata(self) -> LocalReportArtifactMetadata: ...
    def assert_identity(self) -> None: ...
    def read_bytes(self, maximum_bytes: int) -> bytes: ...


class LocalReportArtifactReader(Protocol):
    """Aggregate-only dependency: authenticated holds, never staging authority."""

    def hold(
        self,
        metadata: LocalReportArtifactMetadata,
    ) -> AbstractContextManager[HeldLocalReportArtifact]: ...


class LocalReportArtifactStore(LocalReportArtifactReader, Protocol):
    def stage(
        self,
        *,
        artifact_id: str,
        kind: str,
        snapshot_id: str,
        owner_ref: str,
        content: bytes,
        created_at_utc: datetime,
    ) -> AbstractContextManager[HeldLocalReportArtifact]: ...


def read_held_report_artifact(
    held: HeldLocalReportArtifact,
    expected: LocalReportArtifactMetadata,
    now: datetime,
) -> bytes:
    """Provider identity checks bracket the bounded, complete byte read."""
    expected.__post_init__()
    _utc(now)
    if held.metadata != expected or not expected.created_at_utc <= now < expected.expires_at_utc:
        _reject(SafeCode.NOT_PUBLISHED)
    held.assert_identity()
    content = held.read_bytes(MAX_ARTIFACT_BYTES)
    if (
        type(content) is not bytes
        or len(content) != expected.size_bytes
        or sha256(content).hexdigest() != expected.content_sha256
    ):
        _reject(SafeCode.DIGEST_MISMATCH)
    held.assert_identity()
    if held.metadata != expected:
        _reject(SafeCode.INPUT_MISMATCH)
    return content


@dataclass(frozen=True, slots=True, repr=False)
class LocalPublicationProof:
    receipt: LocalPublicationReceipt
    job_id: str
    request_sha256: str
    input_members_sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.receipt, LocalPublicationReceipt):
            _reject()
        self.receipt.__post_init__()
        _count(self.receipt.revision, 1)
        _text(self.job_id, 128)
        _digest(self.request_sha256)
        _digest(self.input_members_sha256)


def publication_proof_to_json(proof: LocalPublicationProof) -> bytes:
    proof.__post_init__()
    return _canonical({"version": PROOF_VERSION, "proof": _wire(proof)})


def publication_proof_from_json(content: bytes) -> LocalPublicationProof:
    """Strict canonical persisted proof; no duplicate keys/coercion/extra fields."""

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                _reject()
            result[key] = value
        return result

    try:
        if type(content) is not bytes or not 0 < len(content) <= MAX_ARTIFACT_BYTES:
            _reject()
        value = json.loads(content, object_pairs_hook=pairs)
        raw = value["proof"]
        receipt = raw["receipt"]
        if type(receipt["published_at_utc"]) is not str:
            _reject()
        result = LocalPublicationProof(
            LocalPublicationReceipt(
                receipt["receipt_id"],
                receipt["snapshot_id"],
                receipt["report_id"],
                receipt["revision"],
                receipt["content_sha256"],
                datetime.fromisoformat(receipt["published_at_utc"]),
            ),
            raw["job_id"],
            raw["request_sha256"],
            raw["input_members_sha256"],
        )
        if publication_proof_to_json(result) != content:
            _reject()
        return result
    except SnapshotContractError, ValueError, TypeError, KeyError, RecursionError:
        pass
    raise SnapshotContractError(SafeCode.INVALID_CONTRACT) from None
