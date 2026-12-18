"""Source-free durable filtered HTML archives; audit commit precedes byte release."""

from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import Connection
from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SafeCode, SnapshotContractError, _reject, _text, _utc
from cardbi.local_validation.ports import LocalActorAuthority
from cardbi.local_validation.report_artifacts import (
    LocalReportArtifactReader,
    LocalReportArtifactStore,
    read_held_report_artifact,
)
from .archive_artifacts import ArchiveRenderer, prepare_archive, proof_from_json, receipt_metadata
from .archive_authority import ArchiveDatasetAuthority
from .archive_contracts import (
    ArchiveRecord,
    ArchiveAudit,
    DashboardArchiveStatus,
    archive_identity,
    authorize,
    status,
)
from .archive_ports import ArchiveReads
from .archive_repository import ArchiveRepository
from .contracts import DashboardQuery, query_sha256
from .dataset_contracts import content_digest


class DashboardArchiveService:
    """Web gets READ plus CONTROL; never the staging provider or Worker store."""

    def __init__(
        self,
        reads: ArchiveReads,
        control: ArchiveRepository,
        parents: ArchiveDatasetAuthority,
        artifacts: LocalReportArtifactReader,
        *,
        actors: LocalActorAuthority,
        clock: Callable[[], datetime],
        renderer: ArchiveRenderer,
    ) -> None:
        if control.worker_configured:
            _reject(SafeCode.UNAUTHORIZED)  # Web composition must not retain Worker SQL capability.
        self._reads, self._control, self._parents, self._artifacts = (
            reads,
            control,
            parents,
            artifacts,
        )
        self._actors, self._clock, self._renderer = actors, clock, renderer

    def _actor(self, query: DashboardQuery, actor: Principal) -> Principal:
        authorize(actor, query)
        current = self._actors.current_principal(actor.actor_ref)
        authorize(current, query, actor.actor_ref)
        return current

    def submit(self, query: DashboardQuery, actor: Principal, key: str) -> DashboardArchiveStatus:
        current = self._actor(query, actor)
        identity, key_hash = archive_identity(actor.actor_ref, key)
        try:
            old = self._reads.get(identity, current.actor_ref)
        except SnapshotContractError as error:
            if error.code != SafeCode.NOT_PUBLISHED:
                raise
        else:
            if old.query != query or old.key_sha256 != key_hash:
                _reject(SafeCode.INPUT_MISMATCH)
            return status(old)  # original frozen renderer/deadline; no renewal or rerender
        with self._parents.hold(query, current) as held:
            spec = self._renderer.spec()  # known server files only, outside DML
            now = self._clock()
            _utc(now)
            row = ArchiveRecord(
                identity,
                current.actor_ref,
                key_hash,
                query,
                held.dataset.dataset_sha256,
                spec,
                now,
                min(now + timedelta(days=1), held.binding.header.expires_at_utc),
            )
            row.__post_init__()
            result = self._control.create(row, held)
        self._actor(query, actor)
        return status(result)

    def get(self, identity: str, actor: Principal) -> DashboardArchiveStatus:
        actor.__post_init__()
        self._actors.current_principal(actor.actor_ref).__post_init__()
        row = self._reads.get(identity, actor.actor_ref)
        self._actor(row.query, actor)
        return status(row)

    def download(self, identity: str, actor: Principal, correlation_id: str) -> bytes:
        actor.__post_init__()
        _text(correlation_id, 128)
        row = self._reads.get(identity, actor.actor_ref)
        current = self._actor(row.query, actor)  # before cells or artifact loads
        row.__post_init__()
        self._control.current(row)
        if row.state != "ready" or row.html is None or row.receipt is None:
            _reject(SafeCode.NOT_PUBLISHED)
        html_meta = row.html
        with self._parents.hold(row.query, current) as parent:
            if parent.dataset.dataset_sha256 != row.dataset_sha256:
                _reject(SafeCode.INPUT_MISMATCH)
            receipt_meta = receipt_metadata(row, parent.binding)
            with (
                self._artifacts.hold(receipt_meta) as receipt,
                self._artifacts.hold(html_meta) as html,
            ):
                encoded = read_held_report_artifact(receipt, receipt_meta, self._clock())
                proof = proof_from_json(encoded)
                proof.check(row, parent.binding)
                content = read_held_report_artifact(html, html_meta, self._clock())

                def guard(native: Connection | None = None) -> None:
                    parent.assert_current(native)
                    self._actor(row.query, actor)
                    self._control.current(row)
                    stamp = self._clock()
                    _utc(stamp)
                    if (
                        not max(html_meta.created_at_utc, receipt_meta.created_at_utc)
                        <= stamp
                        < min(
                            row.expires_at_utc,
                            html_meta.expires_at_utc,
                            receipt_meta.expires_at_utc,
                        )
                    ):
                        _reject(SafeCode.INVALID_TIME)
                    if html.metadata != html_meta or receipt.metadata != receipt_meta:
                        _reject(SafeCode.INPUT_MISMATCH)

                # Full protected hashes outside SQL; only bounded live metadata in audit gate.
                html.assert_identity()
                receipt.assert_identity()
                guard()
                event = ArchiveAudit(
                    content_digest(
                        "cardbi.dashboard-archive-audit.v1",
                        (row.archive_id, actor.actor_ref, correlation_id),
                    ),
                    row.archive_id,
                    row.actor_ref,
                    row.query.snapshot_id,
                    query_sha256(row.query),
                    correlation_id,
                    self._clock(),
                    row.expires_at_utc,
                )
                self._control.audit(row, event, guard)  # commit or original readback before bytes
                html.assert_identity()
                receipt.assert_identity()
                guard()
            parent.assert_current()
        self._actor(row.query, actor)
        self._control.current(row)
        binding = self._parents.binding(row.query, current)
        if binding != parent.binding:
            _reject(SafeCode.INPUT_MISMATCH)
        if self._reads.get(row.archive_id, row.actor_ref) != row:
            _reject(SafeCode.INPUT_MISMATCH)
        self._actor(row.query, actor)
        # This fresh clock follows all long reads, audit and normal context exits.
        final = self._clock()
        _utc(final)
        if final >= min(row.expires_at_utc, html_meta.expires_at_utc, receipt_meta.expires_at_utc):
            _reject(SafeCode.INVALID_TIME)
        return content


class ArchivePump:
    def __init__(
        self,
        worker: ArchiveRepository,
        parents: ArchiveDatasetAuthority,
        artifacts: LocalReportArtifactStore,
        *,
        actors: LocalActorAuthority,
        clock: Callable[[], datetime],
        renderer: ArchiveRenderer,
    ) -> None:
        self._worker, self._parents, self._artifacts = worker, parents, artifacts
        self._actors, self._clock, self._renderer = actors, clock, renderer

    def tick(self, now: datetime) -> bool:
        _utc(now)
        claim = self._worker.claim(now)
        if claim is None:
            return False
        try:
            actor = self._actors.current_principal(claim.record.actor_ref)
            authorize(actor, claim.record.query, claim.record.actor_ref)
            with self._parents.hold(claim.record.query, actor) as parent:
                if parent.dataset.dataset_sha256 != claim.record.dataset_sha256:
                    _reject(SafeCode.INPUT_MISMATCH)
                with prepare_archive(
                    claim.record, parent, self._artifacts, self._renderer
                ) as candidate:
                    self._worker.finish(claim, candidate)
        except Exception as error:
            unknown = (
                isinstance(error, SnapshotContractError) and error.code == SafeCode.COMMIT_UNKNOWN
            )
            self._worker.fail(claim, unknown=unknown)
        return True
