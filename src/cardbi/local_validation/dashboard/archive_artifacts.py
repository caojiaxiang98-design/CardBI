"""Closed archive receipts and private live artifact candidates, never READY flags."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path

from sqlalchemy import Connection
from cardbi.contracts.report_input import (
    SafeCode,
    SnapshotContractError,
    _canonical,
    _digest,
    _reject,
    _utc,
    _wire,
)
from cardbi.local_validation.report_artifacts import (
    DASHBOARD_HTML_KIND,
    DASHBOARD_RECEIPT_KIND,
    MAX_ARTIFACT_BYTES,
    HeldLocalReportArtifact,
    LocalReportArtifactMetadata,
    LocalReportArtifactStore,
    read_held_report_artifact,
)
from .archive_authority import HeldArchiveDataset, ParentBinding
from .archive_contracts import ArchiveRecord, RenderSpec
from .archive_rendering import RENDERER_VERSION, render_dashboard_archive
from .contracts import DashboardView, query_sha256
from .dataset_contracts import content_digest
from .serialization import to_json

_CANDIDATE = object()
PROOF_VERSION = "cardbi.dashboard-archive-receipt.v1"


class ArchiveRenderer:
    def spec(self) -> RenderSpec:
        root = Path(__file__).parents[2]
        template = (root / "web/templates/dashboard/archive.html").read_bytes()
        start, finish = template.index(b"<style>") + 7, template.index(b"</style>")
        chart_code = b"".join(
            (root / name).read_bytes()
            for name in (
                "local_validation/dashboard/archive_rendering.py",
                "local_validation/dashboard/svg.py",
                "local_validation/dashboard/labels.py",
                "local_validation/dashboard/presentation.py",
                "local_validation/dashboard/table_projection.py",
                "local_validation/dashboard/query_core.py",
                "web/presentation.py",
            )
        )
        return RenderSpec(
            RENDERER_VERSION,
            "cardbi.dashboard-archive.css.v1",
            sha256(template).hexdigest(),
            sha256(template[start:finish]).hexdigest(),
            sha256(chart_code).hexdigest(),
        )

    def render(self, view: DashboardView, expected: RenderSpec) -> bytes:
        if self.spec() != expected:
            _reject(SafeCode.CONFLICTING_VERSION)
        content = render_dashboard_archive(view)
        if self.spec() != expected:
            _reject(SafeCode.CONFLICTING_VERSION)
        return content


def artifact_identity(row: ArchiveRecord, kind: str) -> str:
    if kind not in (DASHBOARD_HTML_KIND, DASHBOARD_RECEIPT_KIND):
        _reject()
    return content_digest(
        "cardbi.dashboard-archive-artifact.v1",
        (kind, row.archive_id, query_sha256(row.query), row.payload_sha256),
    )


@dataclass(frozen=True, slots=True, repr=False)
class ArchiveProof:
    archive_id: str
    actor_ref: str
    snapshot_id: str
    query_sha256: str
    dataset_sha256: str
    publication_id: str
    publication_sha256: str
    render_spec: RenderSpec
    view_sha256: str
    html: LocalReportArtifactMetadata
    expires_at_utc: datetime

    def check(self, row: ArchiveRecord, parent: ParentBinding) -> None:
        self.render_spec.__post_init__()
        self.html.__post_init__()
        _digest(self.view_sha256)
        _utc(self.expires_at_utc)
        if (
            self.archive_id != row.archive_id
            or self.actor_ref != row.actor_ref
            or self.snapshot_id != row.query.snapshot_id
            or self.query_sha256 != query_sha256(row.query)
            or self.dataset_sha256 != row.dataset_sha256
            or self.publication_id != parent.publication.receipt_id
            or self.publication_sha256 != parent.publication.receipt_sha256
            or self.render_spec != row.render_spec
            or self.expires_at_utc != row.expires_at_utc
            or self.expires_at_utc > parent.header.expires_at_utc
            or self.html.kind != DASHBOARD_HTML_KIND
            or self.html.artifact_id != artifact_identity(row, DASHBOARD_HTML_KIND)
            or self.html.owner_ref != row.actor_ref
            or self.html.snapshot_id != row.query.snapshot_id
            or self.html.created_at_utc != row.created_at_utc
            or self.html.expires_at_utc != row.created_at_utc + timedelta(days=30)
            or self.html.object_key != "artifact-" + self.html.artifact_id
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        if row.html is not None and (row.html != self.html or row.view_sha256 != self.view_sha256):
            _reject(SafeCode.INPUT_MISMATCH)


def proof_to_json(proof: ArchiveProof) -> bytes:
    return _canonical({"version": PROOF_VERSION, "proof": _wire(proof)})


def proof_from_json(content: bytes) -> ArchiveProof:
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                _reject()
            result[key] = value
        return result

    try:
        if type(content) is not bytes or not 0 < len(content) <= 65536:
            _reject()
        obj = json.loads(content, object_pairs_hook=pairs)
        if set(obj) != {"version", "proof"} or obj["version"] != PROOF_VERSION:
            _reject()
        raw = obj["proof"]
        if type(raw) is not dict or set(raw) != {f.name for f in fields(ArchiveProof)}:
            _reject()
        spec = RenderSpec(**raw["render_spec"])
        metadata = dict(raw["html"])
        metadata["created_at_utc"] = datetime.fromisoformat(metadata["created_at_utc"])
        metadata["expires_at_utc"] = datetime.fromisoformat(metadata["expires_at_utc"])
        html = LocalReportArtifactMetadata(**metadata)
        result = ArchiveProof(
            **{
                **raw,
                "render_spec": spec,
                "html": html,
                "expires_at_utc": datetime.fromisoformat(raw["expires_at_utc"]),
            }
        )
        if proof_to_json(result) != content:
            _reject()
        return result
    except ValueError, TypeError, KeyError, AttributeError, RecursionError:
        pass
    raise SnapshotContractError(SafeCode.INVALID_CONTRACT) from None


class PreparedArchive:
    """Only prepare_archive mints a candidate, active while BOTH native holds live."""

    def __init__(
        self,
        token: object,
        row: ArchiveRecord,
        parent: HeldArchiveDataset,
        html: HeldLocalReportArtifact,
        receipt: HeldLocalReportArtifact,
        proof: ArchiveProof,
    ) -> None:
        if token is not _CANDIDATE:
            _reject(SafeCode.MISSING_EVIDENCE)
        self.record, self.parent, self.html_hold, self.receipt_hold, self.proof = (
            row,
            parent,
            html,
            receipt,
            proof,
        )
        self.html, self.receipt = html.metadata, receipt.metadata
        self.active = True

    def attest(self, row: ArchiveRecord, native: Connection | None = None) -> None:
        if (
            not self.active
            or self.parent.query != row.query
            or row.archive_id != self.record.archive_id
            or row.payload_sha256 != self.record.payload_sha256
            or self.html_hold.metadata != self.html
            or self.receipt_hold.metadata != self.receipt
        ):
            _reject(SafeCode.MISSING_EVIDENCE)
        self.parent.assert_current(
            native
        )  # bounded header/publication check, no cell/hash/file work
        if self.parent.binding.header.dataset_sha256 != row.dataset_sha256:
            _reject(SafeCode.INPUT_MISMATCH)
        self.proof.check(row, self.parent.binding)


@contextmanager
def prepare_archive(
    row: ArchiveRecord,
    parent: HeldArchiveDataset,
    store: LocalReportArtifactStore,
    renderer: ArchiveRenderer,
) -> Iterator[PreparedArchive]:
    from .presentation import project_dashboard

    row.__post_init__()
    if parent.query != row.query:
        _reject(SafeCode.INPUT_MISMATCH)
    view = project_dashboard(parent.dataset, row.query)
    if view.query_sha256 != query_sha256(row.query) or view.dataset_sha256 != row.dataset_sha256:
        _reject(SafeCode.INPUT_MISMATCH)
    view_hash = sha256(to_json(view)).hexdigest()
    content = renderer.render(view, row.render_spec)
    if type(content) is not bytes or not 0 < len(content) <= MAX_ARTIFACT_BYTES:
        _reject(SafeCode.LIMIT_EXCEEDED)
    with store.stage(
        artifact_id=artifact_identity(row, DASHBOARD_HTML_KIND),
        kind=DASHBOARD_HTML_KIND,
        snapshot_id=row.query.snapshot_id,
        owner_ref=row.actor_ref,
        content=content,
        created_at_utc=row.created_at_utc,
    ) as html:
        if read_held_report_artifact(html, html.metadata, row.created_at_utc) != content:
            _reject(SafeCode.DIGEST_MISMATCH)
        proof = ArchiveProof(
            row.archive_id,
            row.actor_ref,
            row.query.snapshot_id,
            query_sha256(row.query),
            row.dataset_sha256,
            parent.binding.publication.receipt_id,
            parent.binding.publication.receipt_sha256,
            row.render_spec,
            view_hash,
            html.metadata,
            row.expires_at_utc,
        )
        proof.check(row, parent.binding)
        encoded = proof_to_json(proof)
        with store.stage(
            artifact_id=artifact_identity(row, DASHBOARD_RECEIPT_KIND),
            kind=DASHBOARD_RECEIPT_KIND,
            snapshot_id=row.query.snapshot_id,
            owner_ref=row.actor_ref,
            content=encoded,
            created_at_utc=row.created_at_utc,
        ) as receipt:
            expected = LocalReportArtifactMetadata(
                artifact_identity(row, DASHBOARD_RECEIPT_KIND),
                DASHBOARD_RECEIPT_KIND,
                row.actor_ref,
                row.query.snapshot_id,
                "artifact-" + artifact_identity(row, DASHBOARD_RECEIPT_KIND),
                sha256(encoded).hexdigest(),
                len(encoded),
                row.created_at_utc,
                row.created_at_utc + timedelta(days=30),
            )
            if (
                receipt.metadata != expected
                or read_held_report_artifact(receipt, expected, row.created_at_utc) != encoded
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            candidate = PreparedArchive(_CANDIDATE, row, parent, html, receipt, proof)
            try:
                candidate.attest(row)
                yield candidate
                html.assert_identity()
                receipt.assert_identity()
                candidate.attest(row)
            finally:
                candidate.active = False


def receipt_metadata(row: ArchiveRecord, parent: ParentBinding) -> LocalReportArtifactMetadata:
    """Derive exact closed receipt size from frozen fields; never invent size=1.

    l05 persists receipt ID/hash, not a second byte-count. Canonical proof bytes
    are fully reconstructible from the immutable header plus held publication.
    """
    if row.receipt is None or row.html is None or row.view_sha256 is None:
        _reject(SafeCode.MISSING_EVIDENCE)
    proof = ArchiveProof(
        row.archive_id,
        row.actor_ref,
        row.query.snapshot_id,
        query_sha256(row.query),
        row.dataset_sha256,
        parent.publication.receipt_id,
        parent.publication.receipt_sha256,
        row.render_spec,
        row.view_sha256,
        row.html,
        row.expires_at_utc,
    )
    proof.check(row, parent)
    encoded = proof_to_json(proof)
    if (
        row.receipt.artifact_id != artifact_identity(row, DASHBOARD_RECEIPT_KIND)
        or row.receipt.content_sha256 != sha256(encoded).hexdigest()
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    return LocalReportArtifactMetadata(
        row.receipt.artifact_id,
        DASHBOARD_RECEIPT_KIND,
        row.actor_ref,
        row.query.snapshot_id,
        "artifact-" + row.receipt.artifact_id,
        row.receipt.content_sha256,
        len(encoded),
        row.created_at_utc,
        row.created_at_utc + timedelta(days=30),
    )
