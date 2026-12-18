"""Immutable local inputs. No source launch, formal writes, or deletion authority.

Source authority is an injected server adapter which keeps authenticated RAW
held while yielding its revalidated candidate. Its evidence lookup adapter is
deliberately not guessed from Task4's private artifact registry.
"""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
import hashlib
from time import sleep
from typing import Any, Iterator, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, Engine, func, select

from cardbi.contracts import BatchIdentity
from cardbi.contracts.access import Principal
from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow, InputEvidence
from cardbi.contracts.report_input import (
    BuildMode,
    DependencyVersion,
    InputSelection,
    ReportInputManifest,
    SourceTimeState,
    _canonical,
    _count,
    _utc,
    _wire,
    canonical_manifest,
)
from cardbi.ingestion.card_order2.models import TimePrecision, TransactionStatus
from cardbi.local_validation.contracts import (
    LOCAL_REPORT_INPUT_VERSION,
    LocalAttempt,
    LocalAttemptState,
    LocalDimension,
    LocalDimensionOption,
    LocalDimensionOptions,
    LocalDimensionScope,
    LocalErrorCode,
    LocalInputReceipt,
    LocalLaunchEvent,
    LocalLaunchKey,
    LocalLaunchKind,
    LocalMerchantKey,
    LocalPolicy,
    LocalReuseKey,
    LocalRunContext,
)
from cardbi.local_validation.ingestion import LocalValidationError, _validate_source_state
from cardbi.local_validation.local_source_artifacts import LocalSourceError
from cardbi.local_validation.policy import validate_report_spec
from cardbi.local_validation.repository import (
    LocalRepositoryError,
    MySqlLocalJobRepository,
    _cleanup,
    _fail,
    _reuse,
    _reuse_values,
    _source_id,
)
from cardbi.local_validation.schema import (
    local_input_member,
    local_input_version,
    local_job,
    local_job_unit,
    local_launch_event,
    local_ods_row_version,
    local_plan,
    local_snapshot_input,
    local_source_attempt,
    local_source_unit,
)
from cardbi.local_validation.validation_contracts import LocalValidationCandidate
from cardbi.persistence.mapping import PersistedCardOrderVersion
from cardbi.warehouse.inputs import _accepted_digest, _member_digest, validate_fixed_inputs
from cardbi.warehouse.dwd import _identifier


class LocalInputSourceAuthority(Protocol):
    """Trusted offline provider: authenticate native evidence and keep RAW held.

    Must revalidate the complete original/canonical source against durable private
    receipts, not simply echo an input candidate or return a boolean assertion.
    Both normal context exit and identity checks must fail on changed/missing RAW.
    """

    def hold(self, attempt: LocalAttempt) -> AbstractContextManager[LocalValidationCandidate]: ...


def _now() -> datetime:
    return datetime.now(UTC)


def _hash(domain: str, value: object) -> str:
    return hashlib.sha256(_canonical({"domain": domain, "value": _wire(value)})).hexdigest()


def _make_receipt(batch: LocalValidationCandidate, committed: datetime) -> LocalInputReceipt:
    _utc(committed)
    accepted = _accepted_digest(batch.rows)
    identity = _hash(
        "cardbi.local-input.v1",
        (
            batch.evidence,
            accepted,
            tuple(sorted(r.row_version_id for r in batch.rows)),
            batch.raw_count,
            batch.accepted_count,
            batch.duplicate_count,
        ),
    )
    return LocalInputReceipt(
        _hash("cardbi.local-input-receipt.v1", identity),
        identity,
        batch.evidence.attempt_id,
        batch.evidence.reuse_key,
        batch.evidence.raw_sha256 or "",
        accepted,
        _member_digest(identity, (r.row_version_id for r in batch.rows)),
        committed,
        batch.raw_count,
        batch.accepted_count,
        batch.duplicate_count,
    )


def _selection(receipt: LocalInputReceipt) -> InputSelection:
    key = receipt.reuse_key.launch_key
    return InputSelection(
        BatchIdentity(key.source, key.institution_id, key.business_date),
        receipt.input_version_id,
        receipt.attempt_id,
        receipt.raw_sha256,
        receipt.accepted_content_sha256,
    )


def _check_candidate(
    batch: LocalValidationCandidate, current: LocalReuseKey, now: datetime
) -> None:
    batch.__post_init__()
    _utc(now)
    _validate_source_state(batch.evidence)
    if batch.evidence.reuse_key != current:
        _fail(LocalErrorCode.PLAN_STALE)
    if (
        current.parser_version != batch.parser_version
        or current.dedup_version != batch.dedup_version
        or batch.evidence.finished_at_utc > now
        or batch.evidence.finished_at_utc + timedelta(days=LocalPolicy().data_retention_days) <= now
    ):
        _fail(LocalErrorCode.PLAN_EXPIRED)


def _check_lifecycle(
    batch: LocalValidationCandidate,
    attempt: LocalAttempt,
    job: Mapping[Any, Any],
    events: tuple[LocalLaunchEvent, ...],
    context: LocalRunContext | None,
    *,
    now: datetime,
    committing: bool,
) -> None:
    evidence = batch.evidence
    if (
        attempt.attempt_id != evidence.attempt_id
        or attempt.reuse_key != evidence.reuse_key
        or attempt.job_id != job["job_id"]
        or attempt.confirmed_by != job["actor_ref"]
        or attempt.cleanup != evidence.cleanup
        or attempt.reserved_at_utc is None
    ):
        _fail(LocalErrorCode.SOURCE_INCOMPLETE)
    if committing:
        if context is None:
            _fail(LocalErrorCode.LEASE_LOST)
        context.__post_init__()
        if (
            job["state"] != "running"
            or job["owner_token"] != context.owner_token
            or job["fencing_token"] != context.fencing_token
            or job["lease_expires_at_utc"] is None
            or job["lease_expires_at_utc"] <= now
            or context.deadline_utc <= now
        ):
            _fail(LocalErrorCode.LEASE_LOST)
        if job["cancel_requested"]:
            _fail(LocalErrorCode.CANCELLED)
        if (
            job["stage"] != "input_committing"
            or attempt.state not in (LocalAttemptState.LAUNCHED, LocalAttemptState.EXTRACTED)
            or attempt.timeout_seconds != context.policy.timeout_seconds
        ):
            _fail(LocalErrorCode.PLAN_STALE)
    elif attempt.state is not LocalAttemptState.VALIDATED:
        _fail(LocalErrorCode.SOURCE_INCOMPLETE)
    by_kind = {e.kind: e for e in events}
    order = (
        LocalLaunchKind.RESERVED,
        LocalLaunchKind.CONTAINED,
        LocalLaunchKind.RESUMED,
        LocalLaunchKind.CLEANUP,
    )
    if len(events) != 4 or set(by_kind) != set(order):
        _fail(LocalErrorCode.SOURCE_INCOMPLETE)
    reserved, contained, resumed, cleanup = (by_kind[k] for k in order)
    proof = evidence.cleanup
    if (
        any(e.attempt_id != attempt.attempt_id for e in events)
        or not attempt.confirmed_at_utc
        <= reserved.occurred_at_utc
        < contained.occurred_at_utc
        < resumed.occurred_at_utc
        < cleanup.occurred_at_utc
        <= now
        or reserved.occurred_at_utc != attempt.reserved_at_utc
        or reserved.evidence_sha256 != hashlib.sha256(attempt.attempt_id.encode()).hexdigest()
        or contained.process_identity_sha256 is None
        or contained.process_identity_sha256 != resumed.process_identity_sha256
        or contained.process_identity_sha256 != cleanup.process_identity_sha256
        or evidence.launch_event_sha256 != hashlib.sha256(_canonical(_wire(contained))).hexdigest()
        or cleanup.cleanup != proof
        or cleanup.evidence_sha256 != hashlib.sha256(_canonical(_wire(proof))).hexdigest()
        or not resumed.occurred_at_utc < proof.checked_at_utc <= cleanup.occurred_at_utc
        or evidence.started_at_utc > contained.occurred_at_utc
        or evidence.finished_at_utc < resumed.occurred_at_utc
    ):
        _fail(LocalErrorCode.SOURCE_INCOMPLETE)


def _row_values(
    record: PersistedCardOrderVersion,
    attempt: LocalAttempt,
    batch_id: int,
    observed: datetime,
    committed: datetime,
) -> dict[str, Any]:
    values = {f.name: getattr(record, f.name) for f in fields(record)}
    values.update(
        transaction_time_precision=record.transaction_time_precision.value,
        status=record.status.value,
        attempt_id=attempt.attempt_id,
        business_date=attempt.reuse_key.launch_key.business_date,
        source_timezone="Asia/Shanghai",
        system_trace_no=None,
        three_ds_tag=record.three_ds_fee_tag,
        batch_id=batch_id,
        observed_at_utc=observed,
        committed_at_utc=committed,
    )
    for column in local_ods_row_version.c:
        length = getattr(column.type, "length", None)
        value = values.get(column.name)
        if (
            length is not None
            and value is not None
            and (type(value) is not str or len(value) > length)
        ):
            _fail(LocalErrorCode.QUALITY_FAILED)
    return values


def _restore_record(row: Mapping[Any, Any]) -> PersistedCardOrderVersion:
    values = {f.name: row[f.name] for f in fields(PersistedCardOrderVersion)}
    values["transaction_time_precision"] = TimePrecision(values["transaction_time_precision"])
    values["status"] = TransactionStatus(values["status"])
    return PersistedCardOrderVersion(**values)


def _assemble_bundle(
    receipts: tuple[LocalInputReceipt, ...], rows: tuple[FixedInputRow, ...]
) -> FixedInputBundle:
    if not receipts:
        _fail(LocalErrorCode.SOURCE_INCOMPLETE)
    signatures = {
        (
            r.reuse_key.binding_generation,
            r.reuse_key.artifact_sha256,
            r.reuse_key.capability_sha256,
            r.reuse_key.parser_version,
            r.reuse_key.dedup_version,
        )
        for r in receipts
    }
    if len(signatures) != 1:
        _fail(LocalErrorCode.PLAN_STALE)
    dependencies = (
        DependencyVersion(
            "local:input-reuse", "v1", _hash("cardbi.local-input-reuse.v1", tuple(signatures)[0])
        ),
    )
    manifest = ReportInputManifest(
        LOCAL_REPORT_INPUT_VERSION,
        BuildMode.LOCAL_NONFORMAL,
        tuple(_selection(r) for r in receipts),
        dependencies,
        max(r.committed_at_utc for r in receipts),
        SourceTimeState.TIMEZONE_UNCONFIRMED,
        None,
        None,
        "0" * 64,
    )
    manifest = replace(
        manifest, manifest_sha256=hashlib.sha256(canonical_manifest(manifest)).hexdigest()
    )
    evidence = tuple(
        InputEvidence(
            _selection(r),
            r.committed_at_utc,
            r.raw_count,
            r.raw_count,
            r.accepted_count,
            r.duplicate_count,
            0,
            0,
            r.member_sha256,
            True,
        )
        for r in receipts
    )
    bundle = FixedInputBundle(manifest, evidence, rows)
    validate_fixed_inputs(bundle)
    return bundle


def _options(
    scope: LocalDimensionScope, actor: Principal, rows: tuple[FixedInputRow, ...]
) -> LocalDimensionOptions:
    if not set(scope.request.institution_ids) <= set(actor.institution_ids):
        _fail(LocalErrorCode.UNAUTHORIZED, 403)
    expected = set(scope.request.launch_keys)
    covered = {r.reuse_key.launch_key for r in scope.receipts}
    if not covered <= expected or len(covered) != len(scope.receipts):
        _fail(LocalErrorCode.PLAN_STALE)
    selected_ids = {r.input_version_id for r in scope.receipts}
    options: set[LocalDimensionOption] = set()
    names = (
        (LocalDimension.PAYMENT_CHANNEL, "payment_channel_id"),
        (LocalDimension.OWNING_CHANNEL, "owning_channel_id"),
        (LocalDimension.CURRENCY, "currency"),
        (LocalDimension.CARD_TYPE, "card_type"),
        (LocalDimension.PAYMENT_TYPE, "payment_type_id"),
        (LocalDimension.THREE_DS, "three_ds_fee_tag"),
    )
    for row in rows:
        if row.selection.input_version_id not in selected_ids:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)
        record = row.record
        for dimension, name in names:
            value = getattr(record, name)
            if dimension in (
                LocalDimension.PAYMENT_CHANNEL,
                LocalDimension.OWNING_CHANNEL,
                LocalDimension.PAYMENT_TYPE,
            ):
                value = _identifier(value)
            if value:
                options.add(LocalDimensionOption(dimension, value))
        merchant = _identifier(record.merchant_id)
        if merchant != "unknown":
            options.add(
                LocalDimensionOption(
                    LocalDimension.MERCHANT,
                    merchant,
                    LocalMerchantKey(record.institution_id, merchant),
                )
            )
    return LocalDimensionOptions(
        scope,
        tuple(
            sorted(
                options,
                key=lambda o: (
                    o.dimension.value,
                    o.merchant_key.institution_id if o.merchant_key else "",
                    o.value,
                ),
            )
        ),
        tuple(sorted(covered, key=lambda k: (k.business_date, k.institution_id))),
        covered == expected,
    )


@dataclass(frozen=True, slots=True)
class LocalInputRetention:
    input_version_id: str
    eligible: bool
    snapshot_ids: tuple[str, ...]
    active_job_ids: tuple[str, ...]
    shared_live_input_ids: tuple[str, ...]
    dashboard_build_ids: tuple[str, ...] = ()
    preserve_launch_tombstones: bool = field(default=True, init=False)


def _retention_decision(
    identity: str,
    expired: bool,
    snapshots: tuple[str, ...],
    jobs: tuple[str, ...],
    shared: tuple[str, ...],
    builds: tuple[str, ...] = (),
) -> LocalInputRetention:
    return LocalInputRetention(
        identity,
        expired and not (snapshots or jobs or shared or builds),
        tuple(sorted(set(snapshots))),
        tuple(sorted(set(jobs))),
        tuple(sorted(set(shared))),
        tuple(sorted(set(builds))),
    )


class MySqlLocalInputRepository:
    """Worker-owned local DML and read authority; never auto-creates an engine/root.

    The accepted queue repository owns serialization/retry policy. Composition
    reuses that exact transaction runner and codecs; no fact upsert is used.
    """

    def __init__(
        self,
        engine: Engine,
        *,
        source_authority: LocalInputSourceAuthority,
        current_reuse_key: Callable[[LocalLaunchKey], LocalReuseKey],
        worker_context: Callable[[], LocalRunContext],
        clock: Callable[[], datetime] = _now,
        max_attempts: int = 3,
        retry_backoff_seconds: float = 0.01,
        sleeper: Callable[[float], None] = sleep,
    ) -> None:
        self._ledger = MySqlLocalJobRepository(
            engine,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
            sleeper=sleeper,
        )
        self._engine, self._authority, self._current, self._context, self._clock = (
            engine,
            source_authority,
            current_reuse_key,
            worker_context,
            clock,
        )

    def lookup_attempt(self, attempt_id: str) -> LocalAttempt:
        try:
            with self._engine.connect() as connection:
                return self._ledger._attempt(connection, attempt_id)
        except LocalRepositoryError:
            raise
        except Exception:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)

    def _events(self, connection: Connection, attempt_id: str) -> tuple[LocalLaunchEvent, ...]:
        rows = (
            connection.execute(
                select(local_launch_event)
                .where(local_launch_event.c.attempt_id == attempt_id)
                .order_by(local_launch_event.c.occurred_at_utc)
            )
            .mappings()
            .all()
        )
        return tuple(
            LocalLaunchEvent(
                row["event_id"],
                row["attempt_id"],
                LocalLaunchKind(row["kind"]),
                row["occurred_at_utc"],
                row["evidence_sha256"],
                row["process_identity_sha256"],
                _cleanup(row, attempt_id),
            )
            for row in rows
        )

    @contextmanager
    def _authenticated(self, attempt: LocalAttempt) -> Iterator[LocalValidationCandidate]:
        try:
            with self._authority.hold(attempt) as batch:
                if not isinstance(batch, LocalValidationCandidate):
                    _fail(LocalErrorCode.SOURCE_INCOMPLETE)
                _check_candidate(batch, self._current(attempt.reuse_key.launch_key), self._clock())
                if (
                    batch.evidence.attempt_id != attempt.attempt_id
                    or batch.evidence.reuse_key != attempt.reuse_key
                ):
                    _fail(LocalErrorCode.PLAN_STALE)
                yield batch
                _check_candidate(batch, self._current(attempt.reuse_key.launch_key), self._clock())
        except (LocalValidationError, LocalSourceError) as error:
            _fail(error.code)

    def _lifecycle(
        self,
        connection: Connection,
        batch: LocalValidationCandidate,
        context: LocalRunContext | None,
        *,
        committing: bool,
    ) -> LocalAttempt:
        attempt = self._ledger._attempt(connection, batch.evidence.attempt_id)
        native = (
            connection.execute(
                select(local_source_attempt).where(
                    local_source_attempt.c.attempt_id == attempt.attempt_id
                )
            )
            .mappings()
            .one()
        )
        if native["safe_error"] is not None or native["active_slot"] != (1 if committing else None):
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        job_query = select(local_job).where(local_job.c.job_id == attempt.job_id)
        job = (
            connection.execute(job_query.with_for_update() if committing else job_query)
            .mappings()
            .one()
        )
        events = self._events(connection, attempt.attempt_id)
        _check_lifecycle(
            batch, attempt, job, events, context, now=self._clock(), committing=committing
        )
        contained = next(e for e in events if e.kind is LocalLaunchKind.CONTAINED)
        if native["process_identity_sha256"] != contained.process_identity_sha256:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        unit = (
            connection.execute(
                select(local_job_unit).where(
                    local_job_unit.c.job_id == attempt.job_id,
                    local_job_unit.c.attempt_id == attempt.attempt_id,
                )
            )
            .mappings()
            .one()
        )
        if _reuse(unit) != attempt.reuse_key:
            _fail(LocalErrorCode.PLAN_STALE)
        plan = (
            connection.execute(select(local_plan).where(local_plan.c.plan_id == job["plan_id"]))
            .mappings()
            .one()
        )
        key = attempt.reuse_key.launch_key
        within_window = plan["window_start"] <= key.business_date <= plan["window_end"]
        within_comparison = (
            plan["comparison_start"] is not None
            and plan["comparison_end"] is not None
            and plan["comparison_start"] <= key.business_date <= plan["comparison_end"]
        )
        source = (
            connection.execute(
                select(local_source_unit).where(
                    local_source_unit.c.source_unit_id == native["source_unit_id"]
                )
            )
            .mappings()
            .one()
        )
        if (
            plan["actor_ref"] != attempt.confirmed_by
            or unit["plan_id"] != job["plan_id"]
            or plan["confirmed_at_utc"] != attempt.confirmed_at_utc
            or not (within_window or within_comparison)
            or native["source_unit_id"] != _source_id(key)
            or (source["mode"], source["source"], source["institution_id"], source["business_date"])
            != (key.mode.value, key.source, key.institution_id, key.business_date)
            or source["generation"] < 1
            or plan["binding_generation"] != attempt.reuse_key.binding_generation
            or plan["artifact_sha256"] != attempt.reuse_key.artifact_sha256
            or plan["capability_sha256"] != attempt.reuse_key.capability_sha256
            or plan["timeout_seconds"] != attempt.timeout_seconds
            or plan["policy_version"] != LocalPolicy().version
        ):
            _fail(LocalErrorCode.PLAN_STALE)
        return attempt

    def commit(self, batch: LocalValidationCandidate) -> LocalInputReceipt:
        try:
            batch.__post_init__()
            attempt = self.lookup_attempt(batch.evidence.attempt_id)
            with self._authenticated(attempt) as actual:
                if actual != batch:
                    _fail(LocalErrorCode.QUALITY_FAILED)
                context = self._context()

                def operation(connection: Connection) -> LocalInputReceipt:
                    existing = connection.execute(
                        select(local_input_version.c.input_version_id).where(
                            local_input_version.c.attempt_id == attempt.attempt_id
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        receipt = self._ledger._receipt(connection, existing)
                        _assemble_bundle(
                            (receipt,), tuple(self._read_one(connection, receipt, actual))
                        )
                        return receipt
                    live = self._lifecycle(connection, actual, context, committing=True)
                    source = (
                        connection.execute(
                            select(local_source_unit)
                            .where(
                                local_source_unit.c.source_unit_id
                                == _source_id(live.reuse_key.launch_key)
                            )
                            .with_for_update()
                        )
                        .mappings()
                        .one()
                    )
                    if source["active_attempt_id"] != live.attempt_id:
                        _fail(LocalErrorCode.PLAN_STALE)
                    now = self._clock()
                    _check_candidate(actual, self._current(live.reuse_key.launch_key), now)
                    receipt = _make_receipt(actual, now)
                    # Real local surrogate allocation, serialized by the queue gate.
                    batch_id = (
                        connection.execute(
                            select(func.max(local_ods_row_version.c.batch_id))
                        ).scalar_one_or_none()
                        or 0
                    ) + 1
                    _count(batch_id, 1)
                    ordered = sorted(actual.rows, key=lambda r: r.row_version_id)
                    for offset in range(0, len(ordered), 512):
                        page = ordered[offset : offset + 512]
                        found = connection.execute(
                            select(local_ods_row_version.c.row_version_id).where(
                                local_ods_row_version.c.candidate_key_digest.in_(
                                    tuple(record.candidate_key_digest for record in page)
                                )
                            )
                        ).first()
                        # Task6's local provenance gate requires this selection's
                        # own run/RAW. Never relabel an earlier immutable observation.
                        # Exact attempt replay was resolved above; orphans fail closed.
                        if found:
                            _fail(LocalErrorCode.QUALITY_FAILED)
                    for offset in range(0, len(ordered), 512):
                        connection.execute(
                            local_ods_row_version.insert(),
                            [
                                _row_values(
                                    record, live, batch_id, actual.evidence.finished_at_utc, now
                                )
                                for record in ordered[offset : offset + 512]
                            ],
                        )
                    values = {
                        f.name: getattr(receipt, f.name)
                        for f in fields(receipt)
                        if f.name != "reuse_key"
                    }
                    connection.execute(
                        local_input_version.insert().values(
                            **values,
                            **_reuse_values(receipt.reuse_key),
                            conflict_count=0,
                            quarantined_count=0,
                            complete=True,
                        )
                    )
                    for offset in range(0, len(ordered), 512):
                        connection.execute(
                            local_input_member.insert(),
                            [
                                dict(
                                    input_version_id=receipt.input_version_id,
                                    row_version_id=record.row_version_id,
                                    sequence=sequence,
                                )
                                for sequence, record in enumerate(
                                    ordered[offset : offset + 512], offset + 1
                                )
                            ],
                        )
                    connection.execute(
                        local_source_attempt.update()
                        .where(local_source_attempt.c.attempt_id == live.attempt_id)
                        .values(
                            state="validated",
                            active_slot=None,
                            raw_count=receipt.raw_count,
                            accepted_count=receipt.accepted_count,
                            duplicate_count=receipt.duplicate_count,
                        )
                    )
                    connection.execute(
                        local_source_unit.update()
                        .where(local_source_unit.c.source_unit_id == source["source_unit_id"])
                        .values(
                            active_attempt_id=None, generation=local_source_unit.c.generation + 1
                        )
                    )
                    self._ledger._audit(
                        connection,
                        live.confirmed_by,
                        "input_committed",
                        receipt.input_version_id,
                        now,
                    )
                    _assemble_bundle((receipt,), tuple(self._read_one(connection, receipt, actual)))
                    return receipt

                def recover(connection: Connection) -> LocalInputReceipt | None:
                    identity = connection.execute(
                        select(local_input_version.c.input_version_id).where(
                            local_input_version.c.attempt_id == attempt.attempt_id
                        )
                    ).scalar_one_or_none()
                    if identity is None:
                        return None
                    receipt = self._ledger._receipt(connection, identity)
                    _assemble_bundle((receipt,), tuple(self._read_one(connection, receipt, actual)))
                    return receipt

                result = self._ledger._write(operation, recover)
            return result
        except LocalRepositoryError:
            raise
        except Exception:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)

    def _read_one(
        self, connection: Connection, receipt: LocalInputReceipt, actual: LocalValidationCandidate
    ) -> list[FixedInputRow]:
        durable = self._ledger._receipt(connection, receipt.input_version_id)
        if durable != receipt or _make_receipt(actual, receipt.committed_at_utc) != receipt:
            _fail(LocalErrorCode.PLAN_STALE)
        now = self._clock()
        if receipt.committed_at_utc > now or receipt.committed_at_utc + timedelta(days=30) <= now:
            _fail(LocalErrorCode.PLAN_EXPIRED)
        attempt = self._lifecycle(connection, actual, None, committing=False)
        quality = (
            connection.execute(
                select(local_input_version).where(
                    local_input_version.c.input_version_id == receipt.input_version_id
                )
            )
            .mappings()
            .one()
        )
        counts = (
            connection.execute(
                select(local_source_attempt).where(
                    local_source_attempt.c.attempt_id == attempt.attempt_id
                )
            )
            .mappings()
            .one()
        )
        if (
            quality["complete"] != 1
            or quality["conflict_count"] != 0
            or quality["quarantined_count"] != 0
            or any(
                counts[k] != getattr(receipt, k)
                for k in ("raw_count", "accepted_count", "duplicate_count")
            )
        ):
            _fail(LocalErrorCode.QUALITY_FAILED)
        members = (
            connection.execute(
                select(
                    local_input_member.c.sequence,
                    local_input_member.c.row_version_id.label("member_id"),
                    local_ods_row_version,
                )
                .select_from(
                    local_input_member.outerjoin(
                        local_ods_row_version,
                        local_input_member.c.row_version_id
                        == local_ods_row_version.c.row_version_id,
                    )
                )
                .where(local_input_member.c.input_version_id == receipt.input_version_id)
                .order_by(local_input_member.c.sequence)
            )
            .mappings()
            .all()
        )
        expected = {r.row_version_id: r for r in actual.rows}
        if (
            len(members) != len(expected)
            or [r["sequence"] for r in members] != list(range(1, len(members) + 1))
            or {r["member_id"] for r in members} != set(expected)
        ):
            _fail(LocalErrorCode.QUALITY_FAILED)
        result: list[FixedInputRow] = []
        for stored in members:
            if stored["row_version_id"] != stored["member_id"]:
                _fail(LocalErrorCode.QUALITY_FAILED)
            record = _restore_record(stored)
            proposed = expected[record.row_version_id]
            if record != proposed:
                _fail(LocalErrorCode.QUALITY_FAILED)
            origin_id = stored["attempt_id"]
            if (
                origin_id != attempt.attempt_id
                or stored["committed_at_utc"] != receipt.committed_at_utc
                or stored["observed_at_utc"] != actual.evidence.finished_at_utc
                or stored["business_date"] != receipt.reuse_key.launch_key.business_date
                or stored["source_timezone"] != "Asia/Shanghai"
                or stored["three_ds_tag"] != record.three_ds_fee_tag
                or stored["system_trace_no"] is not None
            ):
                _fail(LocalErrorCode.QUALITY_FAILED)
            result.append(
                FixedInputRow(
                    record,
                    _selection(receipt),
                    stored["batch_id"],
                    stored["observed_at_utc"],
                    stored["committed_at_utc"],
                )
            )
        return result

    def read_fixed(self, receipts: tuple[LocalInputReceipt, ...]) -> FixedInputBundle:
        try:
            if (
                type(receipts) is not tuple
                or not receipts
                or len(receipts) > LocalPolicy().max_units
            ):
                _fail(LocalErrorCode.SOURCE_INCOMPLETE)
            if len({r.input_version_id for r in receipts}) != len(receipts):
                _fail(LocalErrorCode.PLAN_STALE)
            rows: list[FixedInputRow] = []
            with self._engine.connect() as connection, ExitStack() as stack:
                for receipt in sorted(receipts, key=lambda r: r.input_version_id):
                    receipt.__post_init__()
                    attempt = self._ledger._attempt(connection, receipt.attempt_id)
                    actual = stack.enter_context(self._authenticated(attempt))
                    rows.extend(self._read_one(connection, receipt, actual))
                result = _assemble_bundle(
                    tuple(
                        sorted(
                            receipts,
                            key=lambda r: (
                                r.reuse_key.launch_key.business_date,
                                r.reuse_key.launch_key.institution_id,
                            ),
                        )
                    ),
                    tuple(
                        sorted(
                            rows,
                            key=lambda r: (r.selection.input_version_id, r.record.row_version_id),
                        )
                    ),
                )
            return result
        except LocalRepositoryError:
            raise
        except Exception:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)

    def dimension_options(
        self, scope: LocalDimensionScope, actor: Principal
    ) -> LocalDimensionOptions:
        try:
            actor.__post_init__()
            validate_report_spec(
                scope.request,
                actor,
                LocalPolicy(),
                self._clock().astimezone(ZoneInfo("Asia/Shanghai")).date(),
            )
            _options(scope, actor, ())
            with self._engine.connect() as connection:
                for receipt in scope.receipts:
                    owner = connection.execute(
                        select(local_job.c.actor_ref)
                        .select_from(
                            local_source_attempt.join(
                                local_job, local_source_attempt.c.job_id == local_job.c.job_id
                            )
                        )
                        .where(local_source_attempt.c.attempt_id == receipt.attempt_id)
                    ).scalar_one()
                    if owner != actor.actor_ref:
                        _fail(LocalErrorCode.UNAUTHORIZED, 403)
            bundle = self.read_fixed(scope.receipts) if scope.receipts else None
            return _options(scope, actor, bundle.rows if bundle is not None else ())
        except LocalRepositoryError:
            raise
        except Exception:
            _fail(LocalErrorCode.UNAUTHORIZED, 403)

    def retention_eligibility(self) -> tuple[LocalInputRetention, ...]:
        """Read-only dependency closure; no file/DML deletion, no budget reset."""
        try:
            now = self._clock()
            with self._engine.connect() as connection:
                inputs = connection.execute(select(local_input_version)).mappings().all()
                results = []
                for row in inputs:
                    identity = row["input_version_id"]
                    snapshots = tuple(
                        connection.execute(
                            select(local_snapshot_input.c.snapshot_id).where(
                                local_snapshot_input.c.input_version_id == identity
                            )
                        ).scalars()
                    )
                    # New dataset dependencies protect even staged candidates.
                    # Absent/unknown dashboard domain must never imply deletable.
                    from cardbi.local_validation.dashboard.retention import (
                        dashboard_input_dependencies,
                        dashboard_build_dependencies,
                    )

                    dashboard = dashboard_input_dependencies(connection, identity)
                    builds = dashboard_build_dependencies(connection, identity)
                    snapshots = tuple(sorted(set(snapshots) | set(dashboard or ())))
                    jobs = tuple(
                        connection.execute(
                            select(local_job.c.job_id)
                            .select_from(
                                local_job_unit.join(
                                    local_job, local_job_unit.c.job_id == local_job.c.job_id
                                )
                            )
                            .where(
                                (local_job_unit.c.input_version_id == identity)
                                | (local_job_unit.c.attempt_id == row["attempt_id"]),
                                local_job.c.state.in_(("queued", "running", "unknown")),
                            )
                        ).scalars()
                    )
                    mine = local_input_member.alias("mine")
                    others = local_input_member.alias("others")
                    shared = tuple(
                        connection.execute(
                            select(others.c.input_version_id)
                            .select_from(
                                mine.join(others, mine.c.row_version_id == others.c.row_version_id)
                            )
                            .where(
                                mine.c.input_version_id == identity,
                                others.c.input_version_id != identity,
                            )
                        ).scalars()
                    )
                    # Expired is not deleted. Any retained shared reference can
                    # still protect an originating RAW through another snapshot.
                    decision = _retention_decision(
                        identity,
                        row["committed_at_utc"] + timedelta(days=30) <= now,
                        snapshots,
                        jobs,
                        shared,
                        builds or (),
                    )
                    results.append(
                        replace(decision, eligible=False)
                        if dashboard is None or builds is None
                        else decision
                    )
                return tuple(results)
        except LocalRepositoryError:
            raise
        except Exception:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
