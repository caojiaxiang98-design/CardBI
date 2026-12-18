"""Local snapshot preparation and durable publication (never formal authority)."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import Connection, Engine, select

from cardbi.contracts.access import Principal

from cardbi.contracts.report_facts import FixedInputBundle
from cardbi.contracts.report_input import (
    BuildMode,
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
from cardbi.local_validation.contracts import (
    LocalAttemptState,
    LocalErrorCode,
    LocalInputReceipt,
    LocalJob,
    LocalJobState,
    LOCAL_REPORT_INPUT_VERSION,
    LocalPlan,
    LocalPolicy,
    LocalPublicationReceipt,
    LocalReportEnvelope,
    LocalStage,
)
from cardbi.local_validation.report_builder import (
    LocalFixedInputReader,
    LocalReportBuilder,
    local_report_request_sha256,
)
from cardbi.local_validation.rendering import render_local_html
from cardbi.local_validation.repository import LocalRepositoryError, MySqlLocalJobRepository
from cardbi.local_validation.serialization import (
    local_report_envelope_from_json,
    local_report_envelope_to_json,
)
from cardbi.local_validation.report_artifacts import (
    HTML_KIND,
    RECEIPT_KIND,
    HeldLocalReportArtifact,
    LocalPublicationProof,
    LocalReportArtifactMetadata,
    LocalReportArtifactReader,
    LocalReportArtifactStore,
    publication_proof_from_json,
    publication_proof_to_json,
    read_held_report_artifact,
)
from cardbi.local_validation.schema import (
    local_artifact,
    local_input_version,
    local_report_pointer,
    local_report_snapshot,
    local_snapshot_input,
)
from cardbi.warehouse.inputs import validate_fixed_inputs

if TYPE_CHECKING:
    from cardbi.local_validation.control_contracts import LocalPublishedReport


def _safe[T](operation: Callable[[], T]) -> T:
    code = SafeCode.VALIDATION_FAILED.value
    local_error: tuple[LocalErrorCode, int] | None = None
    try:
        return operation()
    except SnapshotContractError as error:
        code = error.code
    except LocalRepositoryError as error:
        local_error = error.code, error.status_code
    except Exception:
        # Runtime providers/drivers must never leak paths, payloads or credentials.
        pass
    if local_error is not None:
        raise LocalRepositoryError(*local_error) from None
    raise SnapshotContractError(code) from None


@dataclass(frozen=True, slots=True, repr=False)
class LocalSnapshotWriteContext:
    """Trusted runtime capability; never persisted in report/proof bytes."""

    job_id: str
    owner_token: str
    fencing_token: int

    def __post_init__(self) -> None:
        _text(self.job_id, 128)
        _text(self.owner_token, 128)
        _count(self.fencing_token, 1)


@dataclass(frozen=True, slots=True, repr=False)
class LocalSnapshotInput:
    input_version_id: str
    member_sha256: str
    dependencies_sha256: str
    dependencies_json: bytes


@dataclass(frozen=True, slots=True, repr=False)
class PreparedLocalSnapshot:
    envelope: LocalReportEnvelope
    model_json: bytes
    content_sha256: str
    html: bytes
    html_sha256: str
    inputs: tuple[LocalSnapshotInput, ...]


class _FixedReader:
    def __init__(self, bundle: FixedInputBundle) -> None:
        self.bundle = bundle

    def read_fixed(self, receipts: tuple[LocalInputReceipt, ...]) -> FixedInputBundle:
        return self.bundle


def prepare_local_snapshot(
    envelope: LocalReportEnvelope,
    inputs: LocalFixedInputReader,
) -> PreparedLocalSnapshot:
    """Authenticate and rebuild once outside transactions; no copied metrics."""

    def prepare() -> PreparedLocalSnapshot:
        canonical = local_report_envelope_to_json(envelope)
        bundle = inputs.read_fixed(envelope.provenance.receipts)
        rebuilt = LocalReportBuilder(_FixedReader(bundle)).build(
            envelope.provenance.receipts,
            envelope.request,
            generated_at_utc=envelope.provenance.generated_at_utc,
        )
        if canonical != local_report_envelope_to_json(rebuilt):
            _reject(SafeCode.RECONCILIATION_FAILED)
        html = render_local_html(envelope)
        dependencies = _canonical(_wire(envelope.provenance.dependencies))
        dependency_sha = sha256(dependencies).hexdigest()
        return PreparedLocalSnapshot(
            envelope,
            canonical,
            sha256(canonical).hexdigest(),
            html,
            sha256(html).hexdigest(),
            tuple(
                LocalSnapshotInput(
                    r.input_version_id, r.member_sha256, dependency_sha, dependencies
                )
                for r in envelope.provenance.receipts
            ),
        )

    return _safe(prepare)


def validate_local_snapshot_job(
    envelope: LocalReportEnvelope,
    job: LocalJob,
    plan: LocalPlan,
    context: LocalSnapshotWriteContext,
    now: datetime,
) -> None:
    """Use freshly loaded job/plan under the queue gate, again inside CAS."""
    _utc(now)
    context.__post_init__()
    if (
        job.job_id != context.job_id
        or job.owner_token != context.owner_token
        or job.fencing_token != context.fencing_token
        or job.state is not LocalJobState.RUNNING
        or job.lease_expires_at_utc is None
        or job.lease_expires_at_utc <= now
    ):
        raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)
    if job.cancel_requested:
        raise LocalRepositoryError(LocalErrorCode.CANCELLED)
    if job.stage is not LocalStage.PUBLISHING:
        _reject(SafeCode.INPUT_MISMATCH)
    _validate_binding(envelope, job, plan, now)


def _validate_binding(
    envelope: LocalReportEnvelope,
    job: LocalJob,
    plan: LocalPlan,
    now: datetime,
) -> None:
    if (
        job.plan_id != plan.plan_id
        or job.actor_ref != plan.actor_ref
        or job.request != plan.request
        or envelope.request != plan.request
        or job.policy != plan.policy
        or plan.request_sha256 != local_report_request_sha256(envelope.request)
        or not job.created_at_utc <= envelope.provenance.generated_at_utc <= now
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    receipts = envelope.provenance.receipts
    if (
        len(job.units) != len(receipts)
        or {u.reuse_key.launch_key for u in job.units} != set(plan.request.launch_keys)
        or len({u.unit_id for u in job.units}) != len(job.units)
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    expected = {r.reuse_key.launch_key: r for r in receipts}
    for unit in job.units:
        if (
            unit.input_receipt != expected.get(unit.reuse_key.launch_key)
            or unit.input_receipt is None
            or unit.reuse_key != unit.input_receipt.reuse_key
            or (
                unit.attempt is not None
                and (
                    unit.attempt.state is not LocalAttemptState.VALIDATED
                    or unit.attempt.attempt_id != unit.input_receipt.attempt_id
                )
            )
            or (
                unit.reuse_key.binding_generation,
                unit.reuse_key.artifact_sha256,
                unit.reuse_key.capability_sha256,
            )
            != (plan.binding_generation, plan.artifact_sha256, plan.capability_sha256)
        ):
            _reject(SafeCode.INPUT_MISMATCH)


def _input_bindings(envelope: LocalReportEnvelope) -> tuple[LocalSnapshotInput, ...]:
    deps = _canonical(_wire(envelope.provenance.dependencies))
    return tuple(
        LocalSnapshotInput(r.input_version_id, r.member_sha256, sha256(deps).hexdigest(), deps)
        for r in envelope.provenance.receipts
    )


def _members_sha(envelope: LocalReportEnvelope) -> str:
    return sha256(
        _canonical(
            {
                "domain": "cardbi.local-snapshot-inputs.v1",
                "inputs": [
                    {
                        "input_version_id": item.input_version_id,
                        "member_sha256": item.member_sha256,
                        "dependencies_sha256": item.dependencies_sha256,
                    }
                    for item in _input_bindings(envelope)
                ],
            }
        )
    ).hexdigest()


def _metadata(row: Mapping[str, Any]) -> LocalReportArtifactMetadata:
    if row["attempt_id"] is not None:
        _reject(SafeCode.INPUT_MISMATCH)
    return LocalReportArtifactMetadata(
        **{key: row[key] for key in LocalReportArtifactMetadata.__dataclass_fields__}
    )


def _metadata_values(metadata: LocalReportArtifactMetadata) -> dict[str, Any]:
    return {key: getattr(metadata, key) for key in metadata.__dataclass_fields__} | {
        "attempt_id": None,
    }


@dataclass(frozen=True, slots=True, repr=False)
class _Frozen:
    envelope: LocalReportEnvelope
    job_id: str
    content_sha256: str
    html: LocalReportArtifactMetadata
    receipt: LocalReportArtifactMetadata | None
    published_at_utc: datetime | None


class MySqlLocalSnapshotRepository:
    """Required trusted inputs/store; publication credentials never enter wire.

    Reuses Task2's queue gate, whole-transaction retry and fresh-read unknown-ACK
    policy through its existing adapter. No source/files/rendering inside CAS.
    This adapter does not complete jobs or authorize cross-job completion reuse.
    """

    def __init__(
        self,
        engine: Engine,
        inputs: LocalFixedInputReader | None,
        artifacts: LocalReportArtifactReader,
        *,
        context: LocalSnapshotWriteContext | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if (
            inputs is not None and not callable(getattr(inputs, "read_fixed", None))
        ) or not callable(getattr(artifacts, "hold", None)):
            _reject(SafeCode.MISSING_EVIDENCE)
        if context is not None:
            if not isinstance(context, LocalSnapshotWriteContext):
                _reject()
            context.__post_init__()
            if inputs is None or not callable(getattr(artifacts, "stage", None)):
                _reject(SafeCode.MISSING_EVIDENCE)
        self.engine, self.inputs, self.artifacts = engine, inputs, artifacts
        self.context = context
        self.clock = clock or (lambda: datetime.now(UTC))
        self._ledger = MySqlLocalJobRepository(engine)

    def _now(self) -> datetime:
        now = self.clock()
        _utc(now)
        return now

    def _job(
        self,
        connection: Connection,
        envelope: LocalReportEnvelope,
        job_id: str,
        *,
        live: bool,
    ) -> LocalJob:
        job = self._ledger._job(connection, job_id)
        plan = self._ledger._load_plan(connection, job.plan_id)
        if live:
            assert self.context is not None
            validate_local_snapshot_job(envelope, job, plan, self.context, self._now())
        else:
            _validate_binding(envelope, job, plan, self._now())
        return job

    def _row(
        self,
        connection: Connection,
        snapshot_id: str,
        *,
        header_only: bool = False,
    ) -> Mapping[str, Any] | None:
        columns = [c for c in local_report_snapshot.c if not header_only or c.name != "model_json"]
        row = (
            connection.execute(
                select(*columns).where(
                    local_report_snapshot.c.snapshot_id == snapshot_id,
                )
            )
            .mappings()
            .first()
        )
        return dict(row) if row is not None else None

    def _check_header(
        self,
        row: Mapping[str, Any],
        envelope: LocalReportEnvelope,
        content_sha: str,
        job_id: str,
    ) -> None:
        _utc(row["created_at_utc"])
        _utc(row["frozen_at_utc"])
        if not row["created_at_utc"] <= row["frozen_at_utc"] <= self._now():
            _reject(SafeCode.INVALID_TIME)
        if row["published_at_utc"] is not None:
            _utc(row["published_at_utc"])
            if not row["frozen_at_utc"] <= row["published_at_utc"] <= self._now():
                _reject(SafeCode.INVALID_TIME)
        if (
            row["snapshot_id"] != envelope.snapshot_id
            or row["job_id"] != job_id
            or row["report_id"] != envelope.model.request.report_id
            or row["mode"] != BuildMode.LOCAL_NONFORMAL.value
            or row["contract_version"] != LOCAL_REPORT_INPUT_VERSION
            or row["request_sha256"] != local_report_request_sha256(envelope.request)
            or row["content_sha256"] != content_sha
            or row["state"] != "frozen"
            or row["created_at_utc"] != envelope.provenance.generated_at_utc
            or row["frozen_at_utc"] is None
        ):
            _reject(SafeCode.INPUT_MISMATCH)

    def _check_inputs(self, connection: Connection, envelope: LocalReportEnvelope) -> None:
        rows = (
            connection.execute(
                select(local_snapshot_input)
                .where(
                    local_snapshot_input.c.snapshot_id == envelope.snapshot_id,
                )
                .limit(LocalPolicy().max_units + 1)
            )
            .mappings()
            .all()
        )
        actual = {
            row["input_version_id"]: (
                row["member_sha256"],
                row["dependencies_sha256"],
                _canonical(row["dependencies_json"]),
            )
            for row in rows
        }
        expected = {
            r.input_version_id: (r.member_sha256, r.dependencies_sha256, r.dependencies_json)
            for r in _input_bindings(envelope)
        }
        if actual != expected:
            _reject(SafeCode.MEMBER_MISMATCH)

    def _load(self, connection: Connection, snapshot_id: str) -> _Frozen | None:
        row = self._row(connection, snapshot_id)
        if row is None:
            return None
        envelope = local_report_envelope_from_json(row["model_json"])
        content_sha = sha256(local_report_envelope_to_json(envelope)).hexdigest()
        self._check_header(row, envelope, content_sha, row["job_id"])
        self._check_inputs(connection, envelope)
        artifacts = (
            connection.execute(
                select(local_artifact)
                .where(
                    local_artifact.c.snapshot_id == snapshot_id,
                    local_artifact.c.kind.in_((HTML_KIND, RECEIPT_KIND)),
                )
                .limit(3)
            )
            .mappings()
            .all()
        )
        html_rows = [r for r in artifacts if r["kind"] == HTML_KIND]
        proof_rows = [r for r in artifacts if r["kind"] == RECEIPT_KIND]
        if len(html_rows) != 1 or len(proof_rows) > 1:
            _reject(SafeCode.MISSING_EVIDENCE)
        html = _metadata(dict(html_rows[0]))
        receipt = _metadata(dict(proof_rows[0])) if proof_rows else None
        if (
            (row["publication_receipt_id"] is None) != (receipt is None)
            or (row["published_at_utc"] is None) != (receipt is None)
            or (receipt is not None and receipt.artifact_id != row["publication_receipt_id"])
        ):
            _reject(SafeCode.NOT_PUBLISHED)
        return _Frozen(envelope, row["job_id"], content_sha, html, receipt, row["published_at_utc"])

    def _authenticate(self, envelope: LocalReportEnvelope) -> None:
        # WRITER replay only. Historical resolve never reconstructs fixed inputs.
        if self.inputs is None:
            _reject(SafeCode.MISSING_EVIDENCE)
        bundle = self.inputs.read_fixed(envelope.provenance.receipts)
        validate_fixed_inputs(bundle)
        base = next(
            (d for d in envelope.provenance.dependencies if d.kind == "local:report-base-manifest"),
            None,
        )
        if base is None or base.sha256 != bundle.manifest.manifest_sha256:
            _reject(SafeCode.INPUT_MISMATCH)

    def _attest_input_headers(self, connection: Connection, envelope: LocalReportEnvelope) -> None:
        """Bounded immutable commit attestations, not RAW/ODS reconstruction.

        The sealed proof and snapshot-input foreign keys bind these committed IDs.
        Compare original versions/bindings, never today's parser/profile policy.
        """
        receipts = envelope.provenance.receipts
        if not 0 < len(receipts) <= LocalPolicy().max_units:
            _reject(SafeCode.LIMIT_EXCEEDED)
        ids = tuple(receipt.input_version_id for receipt in receipts)
        if len(set(ids)) != len(ids):
            _reject(SafeCode.DUPLICATE_INPUT)
        rows = (
            connection.execute(
                select(local_input_version).where(
                    local_input_version.c.input_version_id.in_(ids),
                )
            )
            .mappings()
            .all()
        )
        by_id = {row["input_version_id"]: row for row in rows}
        if len(rows) != len(ids) or set(by_id) != set(ids):
            _reject(SafeCode.MISSING_EVIDENCE)
        now = self._now()
        for receipt in receipts:
            row = by_id[receipt.input_version_id]
            reuse, launch = receipt.reuse_key, receipt.reuse_key.launch_key
            expected = dict(
                input_version_id=receipt.input_version_id,
                receipt_id=receipt.receipt_id,
                attempt_id=receipt.attempt_id,
                mode=launch.mode.value,
                source=launch.source,
                institution_id=launch.institution_id,
                business_date=launch.business_date,
                binding_generation=reuse.binding_generation,
                artifact_sha256=reuse.artifact_sha256,
                capability_sha256=reuse.capability_sha256,
                parser_version=reuse.parser_version,
                dedup_version=reuse.dedup_version,
                raw_sha256=receipt.raw_sha256,
                accepted_content_sha256=receipt.accepted_content_sha256,
                member_sha256=receipt.member_sha256,
                raw_count=receipt.raw_count,
                accepted_count=receipt.accepted_count,
                duplicate_count=receipt.duplicate_count,
                conflict_count=0,
                quarantined_count=0,
                complete=True,
                committed_at_utc=receipt.committed_at_utc,
            )
            for name in (
                "raw_count",
                "accepted_count",
                "duplicate_count",
                "conflict_count",
                "quarantined_count",
            ):
                _count(row[name])
            _utc(row["committed_at_utc"])
            if (
                row["complete"] is not True
                or dict(row) != expected
                or row["raw_count"] != row["accepted_count"] + row["duplicate_count"]
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            expiry = receipt.committed_at_utc + timedelta(days=LocalPolicy().data_retention_days)
            if not receipt.committed_at_utc <= now < expiry:
                _reject(SafeCode.NOT_PUBLISHED)

    def _authorize_frozen(self, frozen: _Frozen, actor: Principal) -> None:
        # Original actor is frozen consistently in both authoritative artifacts;
        # creator job/header association is checked against the protected proof.
        if (
            not isinstance(actor, Principal)
            or frozen.receipt is None
            or actor.actor_ref != frozen.html.owner_ref
            or actor.actor_ref != frozen.receipt.owner_ref
            or not set(frozen.envelope.request.institution_ids) <= set(actor.institution_ids)
        ):
            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED, 403)
        actor.__post_init__()

    def _published(self, frozen: _Frozen, actor_ref: str) -> LocalPublicationReceipt:
        return self._published_content(frozen, actor_ref)[0]

    def _published_content(
        self,
        frozen: _Frozen,
        actor_ref: str,
    ) -> tuple[LocalPublicationReceipt, bytes]:
        with self._hold_published_content(frozen, actor_ref) as content:
            return content

    @contextmanager
    def _hold_published_content(
        self,
        frozen: _Frozen,
        actor_ref: str,
    ) -> Iterator[tuple[LocalPublicationReceipt, bytes]]:
        metadata = frozen.receipt
        if metadata is None or frozen.published_at_utc is None:
            _reject(SafeCode.NOT_PUBLISHED)
        for item in (frozen.html, metadata):
            if item.owner_ref != actor_ref or item.snapshot_id != frozen.envelope.snapshot_id:
                _reject(SafeCode.UNAUTHORIZED)
        consumer_error: BaseException | None = None
        try:
            with ExitStack() as stack:
                html_hold = stack.enter_context(self.artifacts.hold(frozen.html))
                proof_hold = stack.enter_context(self.artifacts.hold(metadata))
                html = read_held_report_artifact(html_hold, frozen.html, self._now())
                proof = publication_proof_from_json(
                    read_held_report_artifact(proof_hold, metadata, self._now())
                )
                receipt = proof.receipt
                if (
                    proof.job_id != frozen.job_id
                    or proof.request_sha256 != local_report_request_sha256(frozen.envelope.request)
                    or proof.input_members_sha256 != _members_sha(frozen.envelope)
                    or receipt.receipt_id != metadata.artifact_id
                    or receipt.content_sha256 != frozen.content_sha256
                    or receipt.snapshot_id != frozen.envelope.snapshot_id
                    or receipt.report_id != frozen.envelope.model.request.report_id
                    or receipt.published_at_utc != frozen.published_at_utc
                ):
                    _reject(SafeCode.INPUT_MISMATCH)
                try:
                    yield receipt, html
                except BaseException as error:
                    consumer_error = error
                    raise
                # Original handles remain open here; no re-open, proof decode,
                # SQL, source authority or rebuild is performed on context exit.
                now = self._now()
                for held, expected in ((html_hold, frozen.html), (proof_hold, metadata)):
                    if (
                        held.metadata != expected
                        or not expected.created_at_utc <= now < expected.expires_at_utc
                    ):
                        _reject(SafeCode.NOT_PUBLISHED)
                    held.assert_identity()
                for input_receipt in frozen.envelope.provenance.receipts:
                    expiry = input_receipt.committed_at_utc + timedelta(
                        days=LocalPolicy().data_retention_days
                    )
                    if not input_receipt.committed_at_utc <= now < expiry:
                        _reject(SafeCode.NOT_PUBLISHED)
            return
        except BaseException:
            if consumer_error is None:
                raise
        # Raise outside the cleanup handler: don't replace the caller's failure
        # or attach provider paths from a second close failure as its context.
        assert consumer_error is not None
        raise consumer_error from None

    def resolve(self, snapshot_id: str, actor: Principal) -> LocalReportEnvelope:
        return _safe(lambda: self._resolve_published(snapshot_id, actor)[0])

    def resolve_html(self, snapshot_id: str, actor: Principal) -> bytes:
        """Return authenticated frozen HTML, never today's template or a path."""
        return _safe(lambda: self._resolve_published(snapshot_id, actor)[1])

    def _resolve_published(
        self,
        snapshot_id: str,
        actor: Principal,
    ) -> tuple[LocalReportEnvelope, bytes]:
        with self._held_resolution(snapshot_id, actor) as (envelope, _, html):
            return envelope, html

    @contextmanager
    def _held_resolution(
        self,
        snapshot_id: str,
        actor: Principal,
    ) -> Iterator[tuple[LocalReportEnvelope, LocalPublicationReceipt, bytes]]:
        _digest(snapshot_id)
        with self.engine.connect() as connection:
            frozen = self._load(connection, snapshot_id)
            if frozen is None or frozen.receipt is None:
                _reject(SafeCode.NOT_PUBLISHED)
            self._authorize_frozen(frozen, actor)
            self._attest_input_headers(connection, frozen.envelope)
        with self._hold_published_content(frozen, actor.actor_ref) as (receipt, html):
            yield frozen.envelope, receipt, html

    def hold_publication(
        self,
        snapshot_id: str,
        actor: Principal,
    ) -> AbstractContextManager[LocalPublishedReport]:
        """Authenticate once before the caller's TX; retain BOTH original holds.

        The immutable DTO is not independently reusable publication authority.
        Consumers must enter this trusted context before their closing TX and
        reject any retained closing callable after this context has exited.
        """

        @contextmanager
        def hold() -> Iterator[LocalPublishedReport]:
            consumer_error: BaseException | None = None
            code = SafeCode.VALIDATION_FAILED.value
            local_error: tuple[LocalErrorCode, int] | None = None
            try:
                from cardbi.local_validation.control_contracts import LocalPublishedReport

                with self._held_resolution(snapshot_id, actor) as (envelope, receipt, _):
                    report = LocalPublishedReport(envelope=envelope, receipt=receipt)
                    try:
                        yield report
                    except BaseException as error:
                        consumer_error = error
                        raise
                return
            except LocalRepositoryError as error:
                local_error = error.code, error.status_code
            except SnapshotContractError as error:
                code = error.code
            except Exception:
                pass
            if consumer_error is not None:
                raise consumer_error from None
            if local_error is not None:
                raise LocalRepositoryError(*local_error) from None
            raise SnapshotContractError(code) from None

        return hold()

    def publish(
        self,
        envelope: LocalReportEnvelope,
        expected_revision: int,
    ) -> LocalPublicationReceipt:
        return _safe(lambda: self._publish(envelope, expected_revision))

    def _publish(
        self,
        envelope: LocalReportEnvelope,
        expected_revision: int,
    ) -> LocalPublicationReceipt:
        _count(expected_revision)
        if expected_revision >= 2**64 - 1:
            _reject(SafeCode.INVALID_COUNT)
        if self.context is None or self.inputs is None:
            raise LocalRepositoryError(LocalErrorCode.UNAUTHORIZED, 403)
        writer = cast(LocalReportArtifactStore, self.artifacts)
        canonical = local_report_envelope_to_json(envelope)
        content_sha = sha256(canonical).hexdigest()
        with self.engine.connect() as connection:
            existing = self._load(connection, envelope.snapshot_id)
            if existing is not None:
                if existing.job_id != self.context.job_id or existing.content_sha256 != content_sha:
                    _reject(SafeCode.INPUT_MISMATCH)
            replay = existing is not None and existing.receipt is not None
            job = self._job(connection, envelope, self.context.job_id, live=not replay)
        if replay:
            assert existing is not None
            self._authenticate(envelope)
            return self._published(existing, job.actor_ref)
        prepared = prepare_local_snapshot(envelope, self.inputs)
        html_id = sha256(
            _canonical(
                {
                    "kind": HTML_KIND,
                    "snapshot": envelope.snapshot_id,
                    "sha256": prepared.html_sha256,
                }
            )
        ).hexdigest()
        html_context: AbstractContextManager[HeldLocalReportArtifact] = (
            self.artifacts.hold(existing.html)
            if existing is not None
            else writer.stage(
                artifact_id=html_id,
                kind=HTML_KIND,
                snapshot_id=envelope.snapshot_id,
                owner_ref=job.actor_ref,
                content=prepared.html,
                created_at_utc=self._now(),
            )
        )
        with html_context as html:
            self._check_staged(html, html_id, HTML_KIND, envelope, job.actor_ref, prepared.html)
            self._freeze(prepared, html.metadata)
            now = self._now()
            receipt_id = sha256(
                _canonical(
                    {
                        "domain": "cardbi.local-publication-id.v1",
                        "job_id": job.job_id,
                        "snapshot": envelope.snapshot_id,
                        "request": local_report_request_sha256(envelope.request),
                        "content": content_sha,
                        "inputs": _members_sha(envelope),
                        "revision": expected_revision + 1,
                        "published_at": _wire(now),
                    }
                )
            ).hexdigest()
            receipt = LocalPublicationReceipt(
                receipt_id,
                envelope.snapshot_id,
                envelope.model.request.report_id,
                expected_revision + 1,
                content_sha,
                now,
            )
            proof = publication_proof_to_json(
                LocalPublicationProof(
                    receipt,
                    job.job_id,
                    local_report_request_sha256(envelope.request),
                    _members_sha(envelope),
                )
            )
            with writer.stage(
                artifact_id=receipt_id,
                kind=RECEIPT_KIND,
                snapshot_id=envelope.snapshot_id,
                owner_ref=job.actor_ref,
                content=proof,
                created_at_utc=now,
            ) as proof_artifact:
                self._check_staged(
                    proof_artifact, receipt_id, RECEIPT_KIND, envelope, job.actor_ref, proof
                )
                html.assert_identity()
                self._cas(
                    prepared, expected_revision, receipt, proof_artifact.metadata, html.metadata
                )
                html.assert_identity()
                proof_artifact.assert_identity()
        # Fresh durable read also authenticates the historical proof on lost acknowledgement.
        with self.engine.connect() as connection:
            published = self._load(connection, envelope.snapshot_id)
        if published is None:
            _reject(SafeCode.COMMIT_UNKNOWN)
        return self._published(published, job.actor_ref)

    def _check_staged(
        self,
        held: HeldLocalReportArtifact,
        artifact_id: str,
        kind: str,
        envelope: LocalReportEnvelope,
        actor_ref: str,
        content: bytes,
    ) -> None:
        metadata = held.metadata
        if (
            metadata.artifact_id != artifact_id
            or metadata.kind != kind
            or metadata.owner_ref != actor_ref
            or metadata.snapshot_id != envelope.snapshot_id
            or read_held_report_artifact(held, metadata, self._now()) != content
        ):
            _reject(SafeCode.INPUT_MISMATCH)

    def _freeze(self, prepared: PreparedLocalSnapshot, html: LocalReportArtifactMetadata) -> None:
        envelope = prepared.envelope
        assert self.context is not None
        context = self.context

        def durable(connection: Connection) -> bool | None:
            frozen = self._load(connection, envelope.snapshot_id)
            if frozen is None:
                return None
            if (
                frozen.job_id != context.job_id
                or frozen.content_sha256 != prepared.content_sha256
                or frozen.html != html
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            return True

        def freeze(connection: Connection) -> bool:
            self._job(connection, envelope, context.job_id, live=True)
            if durable(connection):
                return True
            now = self._now()
            connection.execute(
                local_report_snapshot.insert().values(
                    snapshot_id=envelope.snapshot_id,
                    job_id=context.job_id,
                    report_id=envelope.model.request.report_id,
                    mode=BuildMode.LOCAL_NONFORMAL.value,
                    contract_version=LOCAL_REPORT_INPUT_VERSION,
                    request_sha256=local_report_request_sha256(envelope.request),
                    content_sha256=prepared.content_sha256,
                    state="frozen",
                    model_json=json.loads(prepared.model_json),
                    created_at_utc=envelope.provenance.generated_at_utc,
                    frozen_at_utc=now,
                    publication_receipt_id=None,
                    published_at_utc=None,
                )
            )
            for item in prepared.inputs:
                connection.execute(
                    local_snapshot_input.insert().values(
                        snapshot_id=envelope.snapshot_id,
                        input_version_id=item.input_version_id,
                        member_sha256=item.member_sha256,
                        dependencies_sha256=item.dependencies_sha256,
                        dependencies_json=json.loads(item.dependencies_json),
                    )
                )
            connection.execute(local_artifact.insert().values(**_metadata_values(html)))
            self._ledger._audit(
                connection, html.owner_ref, "snapshot_frozen", envelope.snapshot_id, now
            )
            return True

        self._ledger._write(freeze, durable)

    def _cas(
        self,
        prepared: PreparedLocalSnapshot,
        revision: int,
        receipt: LocalPublicationReceipt,
        proof: LocalReportArtifactMetadata,
        html: LocalReportArtifactMetadata,
    ) -> None:
        envelope = prepared.envelope
        assert self.context is not None
        context = self.context

        def durable(connection: Connection) -> bool | None:
            frozen = self._load(connection, envelope.snapshot_id)
            if frozen is None or frozen.receipt is None:
                return None
            if (
                frozen.job_id != context.job_id
                or frozen.content_sha256 != prepared.content_sha256
                or frozen.html != html
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            pointer = (
                connection.execute(
                    select(local_report_pointer).where(
                        local_report_pointer.c.report_id == envelope.model.request.report_id,
                    )
                )
                .mappings()
                .first()
            )
            if pointer is None:
                return None
            # The pointer may have advanced after our successful commit. A fresh
            # read still requires an internally bound current publication; the
            # original immutable receipt is authenticated outside this DB read.
            current = self._row(connection, pointer["snapshot_id"], header_only=True)
            if (
                current is None
                or current["report_id"] != envelope.model.request.report_id
                or current["publication_receipt_id"] != pointer["publication_receipt_id"]
                or current["published_at_utc"] != pointer["published_at_utc"]
                or current["frozen_at_utc"] is None
                or pointer["revision"] < 1
            ):
                return None
            return True

        def switch(connection: Connection) -> bool:
            # _write already holds Task2's durable queue gate: cancel/lease/fence
            # are reloaded INSIDE this same short CAS transaction.
            self._job(connection, envelope, context.job_id, live=True)
            row = self._row(connection, envelope.snapshot_id, header_only=True)
            if row is None:
                _reject(SafeCode.MISSING_EVIDENCE)
            self._check_header(row, envelope, prepared.content_sha256, context.job_id)
            self._check_inputs(connection, envelope)
            if row["publication_receipt_id"] is not None:
                return True
            now = self._now()
            if not (
                proof.created_at_utc <= now < proof.expires_at_utc
                and html.created_at_utc <= now < html.expires_at_utc
                and row["frozen_at_utc"] <= receipt.published_at_utc <= now
            ):
                _reject(SafeCode.INVALID_TIME)
            pointer = (
                connection.execute(
                    select(local_report_pointer)
                    .where(
                        local_report_pointer.c.report_id == receipt.report_id,
                    )
                    .with_for_update()
                )
                .mappings()
                .first()
            )
            if (0 if pointer is None else pointer["revision"]) != revision:
                _reject(SafeCode.PUBLICATION_CONFLICT)
            if pointer is not None:
                current = self._row(connection, pointer["snapshot_id"], header_only=True)
                if (
                    current is None
                    or current["publication_receipt_id"] != pointer["publication_receipt_id"]
                    or current["published_at_utc"] != pointer["published_at_utc"]
                    or current["created_at_utc"] >= envelope.provenance.generated_at_utc
                ):
                    _reject(SafeCode.PUBLICATION_CONFLICT)
            values = dict(
                snapshot_id=envelope.snapshot_id,
                revision=receipt.revision,
                publication_receipt_id=receipt.receipt_id,
                published_at_utc=receipt.published_at_utc,
            )
            if pointer is None:
                connection.execute(
                    local_report_pointer.insert().values(report_id=receipt.report_id, **values)
                )
            else:
                result = connection.execute(
                    local_report_pointer.update()
                    .where(
                        local_report_pointer.c.report_id == receipt.report_id,
                        local_report_pointer.c.revision == revision,
                    )
                    .values(**values)
                )
                if result.rowcount != 1:
                    _reject(SafeCode.PUBLICATION_CONFLICT)
            connection.execute(local_artifact.insert().values(**_metadata_values(proof)))
            result = connection.execute(
                local_report_snapshot.update()
                .where(
                    local_report_snapshot.c.snapshot_id == envelope.snapshot_id,
                    local_report_snapshot.c.publication_receipt_id.is_(None),
                )
                .values(
                    publication_receipt_id=receipt.receipt_id,
                    published_at_utc=receipt.published_at_utc,
                )
            )
            if result.rowcount != 1:
                _reject(SafeCode.PUBLICATION_CONFLICT)
            self._ledger._audit(
                connection, proof.owner_ref, "snapshot_published", envelope.snapshot_id, now
            )
            return True

        self._ledger._write(switch, durable)
