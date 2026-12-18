"""Transactional MySQL ledger for one managed SmartBI extraction unit."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
import re
from pathlib import PurePosixPath, PureWindowsPath
from uuid import uuid4

from sqlalchemy import Connection, Engine, RowMapping, text
from sqlalchemy.exc import DBAPIError

from cardbi.connector.smartbi.package import (
    OrphanReclaimer,
    OrphanReclaimDisposition,
    PackageOrphanIdentity,
)
from cardbi.connector.smartbi.encoding import (
    RetainedCopyOrphanReclaimer,
    StagingOrphanIdentity,
)
from cardbi.connector.smartbi.launch import LaunchIdentity, LaunchRecorder
from cardbi.persistence.errors import (
    PersistenceErrorCode,
    SafePersistenceError,
    raise_safe_persistence_error,
    classify_mysql_error,
)


_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,255}$")
_SAFE_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

P0_START_ATTEMPT_CENSUS_SQL = (
    "SELECT attempt_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind "
    "FROM smartbi_extraction_attempt WHERE unit_id=:unit "
    "ORDER BY attempt_id LIMIT 2 FOR SHARE"
)
P0_START_SCOPE_SQL = (
    "SELECT campaign_id,ordinal FROM p0_campaign_unit "
    "WHERE source_resource_id=:source COLLATE utf8mb4_0900_bin "
    "AND institution_id=:institution COLLATE utf8mb4_0900_bin "
    "AND business_date=:business_date ORDER BY campaign_id,ordinal LIMIT 2"
)
P0_START_INTENT_SQL = (
    "SELECT LOWER(HEX(intent_token)) FROM p0_execution_intent "
    "WHERE campaign_id=:campaign COLLATE utf8mb4_0900_bin AND ordinal=:ordinal FOR SHARE"
)


class LeaseLostError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("smartbi.lease_lost")


class PackageConflictError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("smartbi.package_conflict")


class RecoveryAction(StrEnum):
    NO_RECOVERY_EVIDENCE = "no_recovery_evidence"
    RECOVERY_REQUIRED = "recovery_required"
    PACKAGE_CONFIRMED = "package_confirmed"
    ALREADY_CONFIRMED = "already_confirmed"
    ALREADY_ACKNOWLEDGED = "already_acknowledged"


class OrphanKind(StrEnum):
    RETAINED_COPY_FILE = "retained_copy_file"
    RAW_PACKAGE_DIRECTORY = "raw_package_directory"


class OrphanLocation(StrEnum):
    MANAGED_STAGING = "managed_staging"


class AttemptKind(StrEnum):
    SOURCE = "source"
    CANCELLATION = "cancellation"


class SourceEffectState(StrEnum):
    NONE = "none"
    ACTIVE = "active"
    LAUNCHED = "launched"
    UNKNOWN = "unknown"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class AttemptIdentity:
    durable_id: str
    source_run_id: str
    source_attempt: int
    retry_ordinal: int
    kind: AttemptKind

    def __post_init__(self) -> None:
        if not _SAFE_ID.fullmatch(self.durable_id) or len(self.durable_id) > 64:
            raise ValueError("durable attempt identity must fit VARCHAR(64)")
        if not self.source_run_id or len(self.source_run_id.encode("utf-8")) > 64:
            raise ValueError("source run identity must fit VARCHAR(64)")
        if type(self.source_attempt) is not int or not 1 <= self.source_attempt <= 2_147_483_647:
            raise ValueError("source attempt out of bounds")
        if type(self.retry_ordinal) is not int or not 1 <= self.retry_ordinal <= 6:
            raise ValueError("retry ordinal out of bounds")
        if not isinstance(self.kind, AttemptKind):
            raise TypeError("attempt kind required")


@dataclass(frozen=True, slots=True)
class OrphanIdentity:
    candidate_name: str
    volume_id: int
    object_id: int
    kind: OrphanKind = OrphanKind.RAW_PACKAGE_DIRECTORY
    location: OrphanLocation = OrphanLocation.MANAGED_STAGING

    def __post_init__(self) -> None:
        if isinstance(self.kind, str):
            object.__setattr__(self, "kind", OrphanKind(self.kind))
        if isinstance(self.location, str):
            object.__setattr__(self, "location", OrphanLocation(self.location))
        if (
            PurePosixPath(self.candidate_name).name != self.candidate_name
            or PureWindowsPath(self.candidate_name).name != self.candidate_name
            or (
                self.kind is OrphanKind.RAW_PACKAGE_DIRECTORY
                and not self.candidate_name.endswith(".partial")
            )
            or (
                self.kind is OrphanKind.RETAINED_COPY_FILE
                and not self.candidate_name.startswith(".cardbi-copy-")
            )
        ):
            raise ValueError("relative orphan identity required")
        if type(self.volume_id) is not int or self.volume_id < 0:
            raise ValueError("orphan volume identity required")
        if type(self.object_id) is not int or self.object_id < 0:
            raise ValueError("orphan object identity required")


@dataclass(frozen=True, slots=True)
class PublicationReservation:
    candidate_name: str
    kind: OrphanKind = OrphanKind.RAW_PACKAGE_DIRECTORY
    location: OrphanLocation = OrphanLocation.MANAGED_STAGING

    def __post_init__(self) -> None:
        if (
            PurePosixPath(self.candidate_name).name != self.candidate_name
            or PureWindowsPath(self.candidate_name).name != self.candidate_name
            or not self.candidate_name.endswith(".partial")
            or self.kind is not OrphanKind.RAW_PACKAGE_DIRECTORY
            or self.location is not OrphanLocation.MANAGED_STAGING
        ):
            raise ValueError("safe package reservation required")


@dataclass(frozen=True, slots=True)
class OrphanClaim:
    attempt_id: int
    owner: str
    token: str
    identity: OrphanIdentity
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class _Inspection:
    committed: bool
    value: object = None


@dataclass(frozen=True, slots=True)
class UnitIdentity:
    source_resource_id: str
    institution_id: str
    business_date: date

    def __post_init__(self) -> None:
        if not _SAFE_ID.fullmatch(self.source_resource_id) or not _SAFE_ID.fullmatch(
            self.institution_id
        ):
            raise ValueError("safe identity required")
        if not isinstance(self.business_date, date):
            raise ValueError("business_date must be a date")


@dataclass(frozen=True, slots=True)
class Lease:
    unit_id: int
    identity: UnitIdentity
    owner: str
    fencing_token: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PackageEvidence:
    relative_identity: str
    package_sha256: str
    verified_at: datetime
    cli_row_count: int | None = None
    cli_total_rows: int | None = None
    parsed_row_count: int | None = None
    manifest_raw_row_count: int | None = None

    def __post_init__(self) -> None:
        path = PurePosixPath(self.relative_identity)
        win = PureWindowsPath(self.relative_identity)
        if (
            not self.relative_identity
            or path.is_absolute()
            or win.is_absolute()
            or ".." in path.parts
            or "\\" in self.relative_identity
        ):
            raise ValueError("relative package identity required")
        if not _SHA256.fullmatch(self.package_sha256):
            raise ValueError("sha256 must be lowercase hexadecimal")
        _utc(self.verified_at)
        counts = (
            self.cli_row_count,
            self.cli_total_rows,
            self.parsed_row_count,
            self.manifest_raw_row_count,
        )
        if any(value is not None for value in counts):
            if (
                any(type(value) is not int or value < 0 for value in counts)
                or len(set(counts)) != 1
            ):
                raise ValueError("verified package counts must be complete, nonnegative, and equal")


@dataclass(frozen=True, slots=True)
class OperationalFacts:
    checkpoint_at: datetime | None
    last_success_at: datetime | None
    consecutive_transient_failures: int

    def __post_init__(self) -> None:
        for value in (self.checkpoint_at, self.last_success_at):
            if value is not None:
                _utc(value)
        if (
            type(self.consecutive_transient_failures) is not int
            or self.consecutive_transient_failures < 0
        ):
            raise ValueError("consecutive transient failures must be nonnegative")


@dataclass(frozen=True, slots=True)
class AttemptOutcome:
    status: str
    safe_error_code: str | None = None
    package: PackageEvidence | None = None
    orphan: OrphanIdentity | None = None

    @classmethod
    def extracted(
        cls,
        package: PackageEvidence | None = None,
        *,
        orphan: OrphanIdentity | None = None,
    ) -> "AttemptOutcome":
        return cls("extracted", package=package, orphan=orphan)

    @classmethod
    def failed(
        cls,
        safe_error_code: str,
        *,
        orphan: OrphanIdentity | None = None,
    ) -> "AttemptOutcome":
        if not _SAFE_CODE.fullmatch(safe_error_code):
            raise ValueError("safe error code required")
        return cls("failed", safe_error_code, orphan=orphan)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be UTC-aware")
    return value.replace(tzinfo=None)


def _database_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    return value.replace(tzinfo=timezone.utc)


class _ExtractionLedgerRepository:
    """Execute fixed-order, short transactions against the extraction ledger."""

    def __init__(self, engine: Engine, *, initial_checkpoint_date: date) -> None:
        if type(initial_checkpoint_date) is not date:
            raise ValueError("initial checkpoint date required")
        self._engine = engine
        self._initial_checkpoint_date = initial_checkpoint_date

    def acquire_unit(
        self, identity: UnitIdentity, owner: str, duration: timedelta, now: datetime
    ) -> Lease | None:
        if not _SAFE_ID.fullmatch(owner) or duration <= timedelta(0):
            raise ValueError("safe owner and positive lease required")
        now_db = _utc(now)
        expires = now + duration
        with self._engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT IGNORE INTO smartbi_extraction_unit (source_resource_id,institution_id,business_date,status,lease_owner,lease_expires_at_utc,fencing_token,created_at_utc,updated_at_utc) VALUES (:s,:i,:d,'pending',NULL,NULL,0,:n,:n)"
                ),
                {
                    "s": identity.source_resource_id,
                    "i": identity.institution_id,
                    "d": identity.business_date,
                    "n": now_db,
                },
            )
            row = connection.execute(
                text(
                    "SELECT unit_id,status,lease_owner,lease_expires_at_utc,fencing_token FROM smartbi_extraction_unit WHERE source_resource_id=:s AND institution_id=:i AND business_date=:d FOR UPDATE"
                ),
                {
                    "s": identity.source_resource_id,
                    "i": identity.institution_id,
                    "d": identity.business_date,
                },
            ).one()
            if row.lease_expires_at_utc is not None and row.lease_expires_at_utc <= now_db:
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown',"
                        "source_effect_unknown_at_utc=:n WHERE unit_id=:u "
                        "AND source_effect_state IN ('active','launched')"
                    ),
                    {"u": row.unit_id, "n": now_db},
                )
            unresolved_effect = connection.execute(
                text(
                    "SELECT a.attempt_id FROM smartbi_extraction_attempt a "
                    "WHERE a.unit_id=:u AND a.source_effect_state IN ('active','launched','unknown') "
                    "AND NOT EXISTS (SELECT 1 FROM smartbi_source_effect_resolution r "
                    "WHERE r.attempt_id=a.attempt_id AND r.unit_id=a.unit_id "
                    "AND r.source_effect_generation=a.source_effect_generation "
                    "AND a.source_effect_state='unknown' "
                    "AND r.observed_at_utc>=a.source_effect_unknown_at_utc "
                    "AND r.source_resource_id=:s AND r.institution_id=:i "
                    "AND r.business_date=:d AND r.reason='process_absence_verified') "
                    "ORDER BY a.attempt_id DESC LIMIT 1 FOR UPDATE"
                ),
                {
                    "u": row.unit_id,
                    "s": identity.source_resource_id,
                    "i": identity.institution_id,
                    "d": identity.business_date,
                },
            ).scalar_one_or_none()
            if (
                row.status == "acknowledged"
                or (
                    row.lease_expires_at_utc is not None
                    and row.lease_expires_at_utc > now_db
                    and row.lease_owner != owner
                )
                or unresolved_effect is not None
            ):
                return None
            token = int(row.fencing_token) + 1
            connection.execute(
                text(
                    "UPDATE smartbi_extraction_unit SET status=IF(status='pending','running',status),lease_owner=:o,lease_expires_at_utc=:e,fencing_token=:t,updated_at_utc=:n WHERE unit_id=:u"
                ),
                {"o": owner, "e": _utc(expires), "t": token, "n": now_db, "u": row.unit_id},
            )
            return Lease(row.unit_id, identity, owner, token, expires)

    def inspect_acquire_unit(
        self, identity: UnitIdentity, owner: str, expires: datetime
    ) -> Lease | None:
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT unit_id,lease_owner,lease_expires_at_utc,fencing_token FROM "
                        "smartbi_extraction_unit WHERE source_resource_id=:s "
                        "AND institution_id=:i AND business_date=:d"
                    ),
                    {
                        "s": identity.source_resource_id,
                        "i": identity.institution_id,
                        "d": identity.business_date,
                    },
                )
                .mappings()
                .one_or_none()
            )
        if (
            row is None
            or row["lease_owner"] != owner
            or row["lease_expires_at_utc"] != _utc(expires)
        ):
            return None
        return Lease(int(row["unit_id"]), identity, owner, int(row["fencing_token"]), expires)

    def renew_unit(self, lease: Lease, duration: timedelta, now: datetime) -> Lease:
        if duration <= timedelta(0):
            raise ValueError("positive lease duration required")
        expires = now + duration
        with self._engine.begin() as connection:
            self._lock_lease(connection, lease, now)
            result = connection.execute(
                text(
                    "UPDATE smartbi_extraction_unit SET lease_expires_at_utc=:e,updated_at_utc=:n "
                    "WHERE unit_id=:u AND lease_owner=:o AND fencing_token=:f"
                ),
                {
                    "e": _utc(expires),
                    "n": _utc(now),
                    "u": lease.unit_id,
                    "o": lease.owner,
                    "f": lease.fencing_token,
                },
            )
            if result.rowcount != 1:
                raise LeaseLostError()
        return Lease(lease.unit_id, lease.identity, lease.owner, lease.fencing_token, expires)

    def inspect_renew_unit(self, lease: Lease, expires: datetime) -> Lease | None:
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT lease_owner,lease_expires_at_utc,fencing_token FROM "
                        "smartbi_extraction_unit WHERE unit_id=:u"
                    ),
                    {"u": lease.unit_id},
                )
                .mappings()
                .one_or_none()
            )
        if (
            row is None
            or row["lease_owner"] != lease.owner
            or int(row["fencing_token"]) != lease.fencing_token
            or row["lease_expires_at_utc"] != _utc(expires)
        ):
            return None
        return Lease(lease.unit_id, lease.identity, lease.owner, lease.fencing_token, expires)

    def start_attempt(self, lease: Lease, run_id: AttemptIdentity | str, now: datetime) -> int:
        attempt_identity = _normalize_attempt_identity(run_id)
        with self._engine.begin() as connection:
            unit, p0_units = self._lock_authorized_start(connection, lease, attempt_identity, now)
            if p0_units:
                # The source-unit lock serializes starts; this current read must
                # also see a winner committed after an older RR snapshot. Any
                # durable attempt consumes P0's allowance, even after failure.
                attempts = connection.execute(
                    text(P0_START_ATTEMPT_CENSUS_SQL), {"unit": lease.unit_id}
                ).all()
                if attempts and (
                    len(attempts) != 1
                    or tuple(attempts[0])[1:]
                    != (
                        attempt_identity.durable_id,
                        attempt_identity.source_run_id,
                        attempt_identity.source_attempt,
                        attempt_identity.retry_ordinal,
                        attempt_identity.kind.value,
                    )
                ):
                    raise PackageConflictError()
            package_count = connection.execute(
                text("SELECT COUNT(*) FROM smartbi_package WHERE unit_id=:u"),
                {"u": lease.unit_id},
            ).scalar_one()
            if unit["status"] not in {"pending", "running"} or package_count:
                raise PackageConflictError()
            connection.execute(
                text(
                    "INSERT IGNORE INTO smartbi_extraction_attempt "
                    "(unit_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind,"
                    "fencing_token,status,started_at_utc) "
                    "VALUES (:u,:r,:sr,:sa,:ro,:ak,:f,'running',:n)"
                ),
                {
                    "u": lease.unit_id,
                    "r": attempt_identity.durable_id,
                    "sr": attempt_identity.source_run_id,
                    "sa": attempt_identity.source_attempt,
                    "ro": attempt_identity.retry_ordinal,
                    "ak": attempt_identity.kind.value,
                    "f": lease.fencing_token,
                    "n": _utc(now),
                },
            )
            attempt = connection.execute(
                text(
                    "SELECT attempt_id,fencing_token,status FROM smartbi_extraction_attempt "
                    "WHERE unit_id=:u AND run_id=:r FOR SHARE"
                ),
                {"u": lease.unit_id, "r": attempt_identity.durable_id},
            ).one()
            if int(attempt.fencing_token) != lease.fencing_token or attempt.status != "running":
                raise LeaseLostError()
            return int(attempt.attempt_id)

    def inspect_start_attempt(self, lease: Lease, run_id: AttemptIdentity | str) -> int | None:
        attempt_identity = _normalize_attempt_identity(run_id)
        with self._engine.begin() as connection:
            observed_now = _database_utc(
                connection.execute(text("SELECT UTC_TIMESTAMP(6)")).scalar_one()
            )
            if observed_now is None:
                return None
            try:
                self._lock_authorized_start(connection, lease, attempt_identity, observed_now)
            except LeaseLostError, PackageConflictError:
                return None
            row = connection.execute(
                text(
                    "SELECT attempt_id,fencing_token,status,source_run_id,source_attempt,"
                    "retry_ordinal,attempt_kind FROM smartbi_extraction_attempt "
                    "WHERE unit_id=:u AND run_id=:r FOR SHARE"
                ),
                {"u": lease.unit_id, "r": attempt_identity.durable_id},
            ).one_or_none()
        if row is None or tuple(row)[1:] != (
            lease.fencing_token,
            "running",
            attempt_identity.source_run_id,
            attempt_identity.source_attempt,
            attempt_identity.retry_ordinal,
            attempt_identity.kind.value,
        ):
            return None
        return int(row.attempt_id)

    def _lock_authorized_start(
        self,
        connection: Connection,
        lease: Lease,
        attempt_identity: AttemptIdentity,
        now: datetime,
    ) -> tuple[RowMapping, list[tuple[str, int]]]:
        scope_parameters = {
            "source": lease.identity.source_resource_id,
            "institution": lease.identity.institution_id,
            "business_date": lease.identity.business_date,
        }
        discovered = [
            (str(campaign_id), int(ordinal))
            for campaign_id, ordinal in connection.execute(
                text(P0_START_SCOPE_SQL), scope_parameters
            )
        ]
        if discovered:
            # P0 uses the campaign's global source -> unit -> campaign order.
            # Acquiring the target lease first would invert that order when two
            # different campaign units start concurrently.
            for campaign_id, ordinal in discovered:
                authorized = connection.execute(
                    text("CALL validate_p0_source_start(:campaign,:ordinal,:token)"),
                    {
                        "campaign": campaign_id,
                        "ordinal": ordinal,
                        "token": attempt_identity.source_run_id,
                    },
                ).scalar_one()
                if authorized != 1:
                    raise PackageConflictError()
            unit = self._lock_lease(connection, lease, now)
        else:
            # Ordinary Round 2 retains source -> registration-gap order, the
            # same order used by P0 registration. The current locking read below
            # prevents a concurrent registration from being silently missed.
            unit = self._lock_lease(connection, lease, now)
        p0_units = [
            (str(campaign_id), int(ordinal))
            for campaign_id, ordinal in connection.execute(
                text(P0_START_SCOPE_SQL + " FOR SHARE"), scope_parameters
            )
        ]
        if p0_units != discovered:
            raise PackageConflictError()
        if p0_units:
            intent_tokens = [
                str(token)
                for campaign_id, ordinal in p0_units
                for token in connection.execute(
                    text(P0_START_INTENT_SQL), {"campaign": campaign_id, "ordinal": ordinal}
                ).scalars()
            ]
            if len(intent_tokens) != 1 or intent_tokens[0] != attempt_identity.source_run_id:
                raise PackageConflictError()
            if (
                attempt_identity.source_attempt != 1
                or attempt_identity.retry_ordinal != 1
                or attempt_identity.kind is not AttemptKind.SOURCE
            ):
                raise PackageConflictError()
        return unit, p0_units

    def mark_source_effect_active(self, lease: Lease, attempt_id: int, now: datetime) -> int:
        with self._engine.begin() as connection:
            self._lock_lease(connection, lease, now)
            result = connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET source_effect_state='active',"
                    "source_effect_generation=source_effect_generation+1,"
                    "source_effect_started_at_utc=:n,source_effect_unknown_at_utc=NULL "
                    "WHERE attempt_id=:a AND unit_id=:u "
                    "AND fencing_token=:f AND status='running' AND source_effect_state='none'"
                ),
                {"n": _utc(now), "a": attempt_id, "u": lease.unit_id, "f": lease.fencing_token},
            )
            if result.rowcount != 1:
                raise LeaseLostError()
            return int(
                connection.execute(
                    text(
                        "SELECT source_effect_generation FROM smartbi_extraction_attempt WHERE attempt_id=:a"
                    ),
                    {"a": attempt_id},
                ).scalar_one()
            )

    @contextmanager
    def source_launch_guard(
        self, lease: Lease, attempt_id: int, generation: int, clock: Callable[[], datetime]
    ) -> Iterator[LaunchRecorder]:
        """Commit a contained launch before the runner can permit source execution.

        No transaction retry may encompass this yield: it performs an external effect.
        """
        with self._engine.begin() as connection:
            # Discover immutable identity without taking an attempt lock. P0's
            # global scope must be locked before the target lease and attempt;
            # the final locked read below rechecks this discovery before yield.
            identity_row = connection.execute(
                text(
                    "SELECT run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind "
                    "FROM smartbi_extraction_attempt WHERE attempt_id=:a AND unit_id=:u"
                ),
                {"a": attempt_id, "u": lease.unit_id},
            ).one_or_none()
            if identity_row is None:
                raise LeaseLostError()
            attempt_identity = AttemptIdentity(
                str(identity_row.run_id),
                str(identity_row.source_run_id),
                int(identity_row.source_attempt),
                int(identity_row.retry_ordinal),
                AttemptKind(identity_row.attempt_kind),
            )
            self._lock_authorized_start(connection, lease, attempt_identity, clock())
            row = connection.execute(
                text(
                    "SELECT status,fencing_token,source_effect_state,source_effect_generation,"
                    "source_effect_unknown_at_utc,run_id,source_run_id,source_attempt,"
                    "retry_ordinal,attempt_kind FROM smartbi_extraction_attempt "
                    "WHERE attempt_id=:a AND unit_id=:u FOR UPDATE"
                ),
                {"a": attempt_id, "u": lease.unit_id},
            ).one_or_none()
            if row is None or tuple(row) != (
                "running",
                lease.fencing_token,
                "active",
                generation,
                None,
                *tuple(identity_row),
            ):
                raise LeaseLostError()
            if (
                connection.execute(
                    text(
                        "SELECT 1 FROM smartbi_source_effect_resolution WHERE attempt_id=:a "
                        "AND source_effect_generation=:g LIMIT 1"
                    ),
                    {"a": attempt_id, "g": generation},
                ).scalar_one_or_none()
                is not None
            ):
                raise LeaseLostError()
            # Recheck time after any lock wait, not the time before obtaining locks.
            self._lock_lease(connection, lease, clock())
            recorded = False

            def record_launch(identity: LaunchIdentity) -> None:
                nonlocal recorded
                if type(identity) is not LaunchIdentity or recorded:
                    raise LeaseLostError()
                # This statement also proves that the original transaction still
                # owns its session after OS creation. Never reconnect or retry it.
                self._lock_lease(connection, lease, clock())
                result = connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET source_effect_state='launched',"
                        "source_launch_id=:id,source_launch_pid=:pid,source_launched_at_utc=:n "
                        "WHERE attempt_id=:a AND unit_id=:u AND fencing_token=:f "
                        "AND status='running' AND source_effect_state='active' "
                        "AND source_effect_generation=:g AND source_launch_id IS NULL"
                    ),
                    {
                        "id": identity.token,
                        "pid": identity.process_id,
                        "n": _utc(clock()),
                        "a": attempt_id,
                        "u": lease.unit_id,
                        "f": lease.fencing_token,
                        "g": generation,
                    },
                )
                if result.rowcount != 1:
                    raise LeaseLostError()
                recorded = True

            yield record_launch
            if not recorded:
                raise LeaseLostError()
            self._lock_lease(connection, lease, clock())

    def inspect_source_activation(self, lease: Lease, attempt_id: int, now: datetime) -> int | None:
        """Recover only this exact committed activation; launch still needs its guard."""
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT a.source_effect_generation FROM smartbi_extraction_attempt a "
                    "JOIN smartbi_extraction_unit u ON u.unit_id=a.unit_id "
                    "WHERE a.attempt_id=:a AND a.unit_id=:u AND a.fencing_token=:f "
                    "AND u.fencing_token=:f AND u.lease_owner=:o "
                    "AND a.status='running' AND a.source_effect_state='active' "
                    "AND a.source_effect_started_at_utc=:n AND a.source_effect_unknown_at_utc IS NULL "
                    "AND u.source_resource_id=:s AND u.institution_id=:i AND u.business_date=:d"
                ),
                {
                    "a": attempt_id,
                    "u": lease.unit_id,
                    "f": lease.fencing_token,
                    "o": lease.owner,
                    "n": _utc(now),
                    "s": lease.identity.source_resource_id,
                    "i": lease.identity.institution_id,
                    "d": lease.identity.business_date,
                },
            ).scalar_one_or_none()
        return None if row is None else int(row)

    def mark_source_effect_unknown(self, lease: Lease, attempt_id: int, now: datetime) -> None:
        with self._engine.begin() as connection:
            self._lock_lease(connection, lease, now)
            result = connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown',"
                    "source_effect_unknown_at_utc=:n "
                    "WHERE attempt_id=:a AND unit_id=:u AND fencing_token=:f "
                    "AND source_effect_state IN ('active','launched')"
                ),
                {"a": attempt_id, "u": lease.unit_id, "f": lease.fencing_token, "n": _utc(now)},
            )
            if result.rowcount != 1:
                raise LeaseLostError()

    def mark_source_effect_stopped(self, lease: Lease, attempt_id: int, now: datetime) -> None:
        with self._engine.begin() as connection:
            self._lock_lease(connection, lease, now)
            result = connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET source_effect_state='stopped',"
                    "source_effect_stopped_at_utc=:n WHERE attempt_id=:a AND unit_id=:u "
                    "AND fencing_token=:f AND source_effect_state IN ('active','launched','unknown')"
                ),
                {"n": _utc(now), "a": attempt_id, "u": lease.unit_id, "f": lease.fencing_token},
            )
            if result.rowcount != 1:
                raise LeaseLostError()

    def inspect_source_effect(self, attempt_id: int) -> SourceEffectState:
        with self._engine.connect() as connection:
            value = connection.execute(
                text(
                    "SELECT source_effect_state FROM smartbi_extraction_attempt WHERE attempt_id=:a"
                ),
                {"a": attempt_id},
            ).scalar_one()
        return SourceEffectState(str(value))

    def record_publication_evidence(
        self,
        lease: Lease,
        attempt_id: int,
        now: datetime,
        *,
        package: PackageEvidence | None = None,
        orphan: OrphanIdentity | None = None,
    ) -> None:
        if package is None and orphan is None:
            raise ValueError("publication evidence required")
        with self._engine.begin() as connection:
            self._lock_lease(connection, lease, now)
            result = connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET "
                    "package_candidate_identity=COALESCE(:p,package_candidate_identity),"
                    "package_candidate_sha256=COALESCE(UNHEX(:h),package_candidate_sha256),"
                    "orphan_candidate_name=COALESCE(:o,orphan_candidate_name),"
                    "orphan_volume_id=COALESCE(:v,orphan_volume_id),"
                    "orphan_object_id=COALESCE(:x,orphan_object_id),"
                    "orphan_kind=COALESCE(:ok,orphan_kind),"
                    "orphan_location=COALESCE(:ol,orphan_location),"
                    "orphan_state=IF(:o IS NULL,orphan_state,'pending'),"
                    "orphan_updated_at_utc=IF(:o IS NULL,orphan_updated_at_utc,:n),"
                    "status=IF(:p IS NULL,status,'extracted'),"
                    "finished_at_utc=IF(:p IS NULL,finished_at_utc,:n) "
                    "WHERE attempt_id=:a AND unit_id=:u AND fencing_token=:f "
                    "AND status='running' AND (:o IS NULL OR "
                    "(orphan_candidate_name=:o AND orphan_kind=:ok AND orphan_location=:ol "
                    "AND (orphan_volume_id IS NULL OR orphan_volume_id=:v) "
                    "AND (orphan_object_id IS NULL OR orphan_object_id=:x)))"
                ),
                {
                    "p": package.relative_identity if package else None,
                    "h": package.package_sha256 if package else None,
                    "o": orphan.candidate_name if orphan else None,
                    "v": orphan.volume_id if orphan else None,
                    "x": orphan.object_id if orphan else None,
                    "ok": orphan.kind.value if orphan else None,
                    "ol": orphan.location.value if orphan else None,
                    "n": _utc(now),
                    "a": attempt_id,
                    "u": lease.unit_id,
                    "f": lease.fencing_token,
                },
            )
            if result.rowcount != 1:
                raise LeaseLostError()
            if package is not None:
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_unit SET status='extracted',updated_at_utc=:n "
                        "WHERE unit_id=:u AND status='running'"
                    ),
                    {"n": _utc(now), "u": lease.unit_id},
                )

    def reserve_publication_candidate(
        self,
        lease: Lease,
        attempt_id: int,
        reservation: PublicationReservation,
        now: datetime,
    ) -> None:
        with self._engine.begin() as connection:
            self._lock_lease(connection, lease, now)
            result = connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET orphan_candidate_name=:o,"
                    "orphan_kind=:ok,orphan_location=:ol,orphan_state='pending',"
                    "orphan_updated_at_utc=:n WHERE attempt_id=:a AND unit_id=:u "
                    "AND fencing_token=:f AND status='running' "
                    "AND (orphan_candidate_name IS NULL OR "
                    "(orphan_candidate_name=:o AND orphan_volume_id IS NULL "
                    "AND orphan_object_id IS NULL))"
                ),
                {
                    "o": reservation.candidate_name,
                    "ok": reservation.kind.value,
                    "ol": reservation.location.value,
                    "n": _utc(now),
                    "a": attempt_id,
                    "u": lease.unit_id,
                    "f": lease.fencing_token,
                },
            )
            if result.rowcount != 1:
                raise LeaseLostError()

    def inspect_publication_reservation(
        self, lease: Lease, attempt_id: int, reservation: PublicationReservation
    ) -> bool:
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT orphan_candidate_name,orphan_kind,orphan_location,orphan_state "
                        "FROM smartbi_extraction_attempt WHERE attempt_id=:a AND unit_id=:u "
                        "AND fencing_token=:f"
                    ),
                    {"a": attempt_id, "u": lease.unit_id, "f": lease.fencing_token},
                )
                .mappings()
                .one_or_none()
            )
        return bool(
            row is not None
            and row["orphan_candidate_name"] == reservation.candidate_name
            and row["orphan_kind"] == reservation.kind.value
            and row["orphan_location"] == reservation.location.value
            and row["orphan_state"] == "pending"
        )

    def inspect_publication_evidence(
        self,
        lease: Lease,
        attempt_id: int,
        *,
        package: PackageEvidence | None = None,
        orphan: OrphanIdentity | None = None,
    ) -> bool:
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT package_candidate_identity,HEX(package_candidate_sha256) digest,"
                        "orphan_candidate_name,orphan_volume_id,orphan_object_id,orphan_kind,"
                        "orphan_location,orphan_state FROM smartbi_extraction_attempt "
                        "WHERE attempt_id=:a AND unit_id=:u AND fencing_token=:f"
                    ),
                    {"a": attempt_id, "u": lease.unit_id, "f": lease.fencing_token},
                )
                .mappings()
                .one_or_none()
            )
        return bool(
            row is not None
            and (
                package is None
                or (
                    row["package_candidate_identity"] == package.relative_identity
                    and str(row["digest"]).lower() == package.package_sha256
                )
            )
            and (
                orphan is None
                or (
                    row["orphan_candidate_name"] == orphan.candidate_name
                    and row["orphan_volume_id"] == orphan.volume_id
                    and row["orphan_object_id"] == orphan.object_id
                    and row["orphan_kind"] == orphan.kind.value
                    and row["orphan_location"] == orphan.location.value
                    and row["orphan_state"] == "pending"
                )
            )
        )

    def record_attempt(
        self, lease: Lease, attempt_id: int, outcome: AttemptOutcome, now: datetime
    ) -> None:
        if outcome.status not in {"extracted", "failed"}:
            raise ValueError("unsupported attempt outcome")
        with self._engine.begin() as connection:
            row = self._lock_lease(connection, lease, now)
            result = connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET status=:s,safe_error_code=:c,"
                    "package_candidate_identity=:p,package_candidate_sha256=UNHEX(:h),"
                    "orphan_candidate_name=COALESCE(:o,orphan_candidate_name),"
                    "orphan_volume_id=COALESCE(:v,orphan_volume_id),"
                    "orphan_object_id=COALESCE(:x,orphan_object_id),"
                    "orphan_kind=COALESCE(:ok,orphan_kind),"
                    "orphan_location=COALESCE(:ol,orphan_location),"
                    "orphan_state=IF(:o IS NULL,orphan_state,:os),"
                    "orphan_updated_at_utc=IF(:o IS NULL,orphan_updated_at_utc,:ou),"
                    "finished_at_utc=:n WHERE attempt_id=:a AND unit_id=:u "
                    "AND fencing_token=:f AND status='running'"
                ),
                {
                    "s": outcome.status,
                    "c": outcome.safe_error_code,
                    "p": outcome.package.relative_identity if outcome.package else None,
                    "h": outcome.package.package_sha256 if outcome.package else None,
                    "o": outcome.orphan.candidate_name if outcome.orphan else None,
                    "v": outcome.orphan.volume_id if outcome.orphan else None,
                    "x": outcome.orphan.object_id if outcome.orphan else None,
                    "ok": outcome.orphan.kind.value if outcome.orphan else None,
                    "ol": outcome.orphan.location.value if outcome.orphan else None,
                    "os": "pending" if outcome.orphan else None,
                    "ou": _utc(now) if outcome.orphan else None,
                    "n": _utc(now),
                    "a": attempt_id,
                    "u": lease.unit_id,
                    "f": lease.fencing_token,
                },
            )
            if result.rowcount != 1:
                raise LeaseLostError()
            if outcome.status == "extracted" and row["status"] == "running":
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_unit SET status='extracted',updated_at_utc=:n WHERE unit_id=:u"
                    ),
                    {"n": _utc(now), "u": lease.unit_id},
                )

    def inspect_record_attempt(
        self, lease: Lease, attempt_id: int, outcome: AttemptOutcome
    ) -> bool:
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT status,safe_error_code,package_candidate_identity,"
                        "HEX(package_candidate_sha256) digest,orphan_candidate_name,"
                        "orphan_volume_id,orphan_object_id,orphan_kind,orphan_location,"
                        "orphan_state "
                        "FROM smartbi_extraction_attempt WHERE attempt_id=:a "
                        "AND unit_id=:u AND fencing_token=:f"
                    ),
                    {"a": attempt_id, "u": lease.unit_id, "f": lease.fencing_token},
                )
                .mappings()
                .one_or_none()
            )
        return bool(
            row is not None
            and row["status"] == outcome.status
            and row["safe_error_code"] == outcome.safe_error_code
            and row["package_candidate_identity"]
            == (outcome.package.relative_identity if outcome.package else None)
            and (str(row["digest"]).lower() if row["digest"] is not None else None)
            == (outcome.package.package_sha256 if outcome.package else None)
            and (
                outcome.orphan is None
                or (
                    row["orphan_candidate_name"] == outcome.orphan.candidate_name
                    and row["orphan_volume_id"] == outcome.orphan.volume_id
                    and row["orphan_object_id"] == outcome.orphan.object_id
                    and row["orphan_kind"] == outcome.orphan.kind.value
                    and row["orphan_location"] == outcome.orphan.location.value
                    and row["orphan_state"] == "pending"
                )
            )
        )

    def confirm_package(
        self, lease: Lease, attempt_id: int, package: PackageEvidence, now: datetime
    ) -> None:
        with self._engine.begin() as connection:
            self._lock_lease(connection, lease, now)
            attempt_row = connection.execute(
                text(
                    "SELECT status,fencing_token FROM smartbi_extraction_attempt "
                    "WHERE attempt_id=:a AND unit_id=:u FOR UPDATE"
                ),
                {"a": attempt_id, "u": lease.unit_id},
            ).one_or_none()
            if (
                attempt_row is None
                or attempt_row.status != "extracted"
                or int(attempt_row.fencing_token) != lease.fencing_token
            ):
                raise PackageConflictError()
            candidate = (
                connection.execute(
                    text(
                        "SELECT package_candidate_identity,HEX(package_candidate_sha256) digest "
                        "FROM smartbi_extraction_attempt WHERE attempt_id=:a"
                    ),
                    {"a": attempt_id},
                )
                .mappings()
                .one()
            )
            if candidate["package_candidate_identity"] is not None and (
                candidate["package_candidate_identity"] != package.relative_identity
                or candidate["digest"].lower() != package.package_sha256
            ):
                raise PackageConflictError()
            self._confirm_locked(
                connection,
                lease,
                attempt_id,
                package,
                now,
                self._initial_checkpoint_date,
            )

    @staticmethod
    def _confirm_locked(
        connection: Connection,
        lease: Lease,
        attempt_id: int,
        package: PackageEvidence,
        now: datetime,
        initial_checkpoint_date: date,
    ) -> None:
        existing = (
            connection.execute(
                text(
                    "SELECT relative_identity,HEX(package_sha256) digest,cli_row_count,"
                    "cli_total_rows,parsed_row_count,manifest_raw_row_count "
                    "FROM smartbi_package WHERE unit_id=:u FOR SHARE"
                ),
                {"u": lease.unit_id},
            )
            .mappings()
            .one_or_none()
        )
        if existing:
            if (
                existing["relative_identity"] != package.relative_identity
                or existing["digest"].lower() != package.package_sha256
                or existing["cli_row_count"] != package.cli_row_count
                or existing["cli_total_rows"] != package.cli_total_rows
                or existing["parsed_row_count"] != package.parsed_row_count
                or existing["manifest_raw_row_count"] != package.manifest_raw_row_count
            ):
                raise PackageConflictError()
        else:
            connection.execute(
                text(
                    "INSERT INTO smartbi_package (unit_id,attempt_id,relative_identity,"
                    "package_sha256,verified_at_utc,confirmed_at_utc,cli_row_count,"
                    "cli_total_rows,parsed_row_count,manifest_raw_row_count) "
                    "VALUES (:u,:a,:r,UNHEX(:h),:v,:n,:cr,:ct,:pr,:mr)"
                ),
                {
                    "u": lease.unit_id,
                    "a": attempt_id,
                    "r": package.relative_identity,
                    "h": package.package_sha256,
                    "v": _utc(package.verified_at),
                    "n": _utc(now),
                    "cr": package.cli_row_count,
                    "ct": package.cli_total_rows,
                    "pr": package.parsed_row_count,
                    "mr": package.manifest_raw_row_count,
                },
            )
        connection.execute(
            text(
                "INSERT IGNORE INTO smartbi_extraction_checkpoint (source_resource_id,institution_id,confirmed_business_date,unit_id,updated_at_utc) VALUES (:s,:i,:d,:u,:n)"
            ),
            {
                "s": lease.identity.source_resource_id,
                "i": lease.identity.institution_id,
                "d": lease.identity.business_date,
                "u": lease.unit_id,
                "n": _utc(now),
            },
        )
        checkpoint = connection.execute(
            text(
                "SELECT confirmed_business_date FROM smartbi_extraction_checkpoint WHERE source_resource_id=:s AND institution_id=:i FOR UPDATE"
            ),
            {"s": lease.identity.source_resource_id, "i": lease.identity.institution_id},
        ).scalar_one()
        if (
            checkpoint == lease.identity.business_date
            and not connection.execute(
                text(
                    "SELECT COUNT(*) FROM smartbi_extraction_checkpoint "
                    "WHERE source_resource_id=:s AND institution_id=:i "
                    "AND confirmed_business_date<:d"
                ),
                {
                    "s": lease.identity.source_resource_id,
                    "i": lease.identity.institution_id,
                    "d": lease.identity.business_date,
                },
            ).scalar_one()
            and lease.identity.business_date != initial_checkpoint_date
        ):
            raise PackageConflictError()
        if (
            lease.identity.business_date < checkpoint
            or lease.identity.business_date > checkpoint + timedelta(days=1)
        ):
            raise PackageConflictError()
        if lease.identity.business_date > checkpoint:
            connection.execute(
                text(
                    "UPDATE smartbi_extraction_checkpoint SET confirmed_business_date=:d,unit_id=:u,updated_at_utc=:n WHERE source_resource_id=:s AND institution_id=:i"
                ),
                {
                    "d": lease.identity.business_date,
                    "u": lease.unit_id,
                    "n": _utc(now),
                    "s": lease.identity.source_resource_id,
                    "i": lease.identity.institution_id,
                },
            )
        connection.execute(
            text(
                "UPDATE smartbi_extraction_unit SET status=IF(status='extracted','packaged',status),updated_at_utc=:n WHERE unit_id=:u"
            ),
            {"n": _utc(now), "u": lease.unit_id},
        )
        connection.execute(
            text(
                "UPDATE smartbi_extraction_attempt SET orphan_state='reclaimed',"
                "orphan_updated_at_utc=:n WHERE attempt_id=:a AND unit_id=:u "
                "AND orphan_candidate_name IS NOT NULL AND orphan_state='pending'"
            ),
            {"n": _utc(now), "a": attempt_id, "u": lease.unit_id},
        )

    def acknowledge(self, lease: Lease, now: datetime) -> None:
        with self._engine.begin() as connection:
            row = self._lock_lease(connection, lease, now)
            if row["status"] not in {"packaged", "delivered", "acknowledged"}:
                raise PackageConflictError()
            connection.execute(
                text(
                    "UPDATE smartbi_extraction_unit SET status='delivered',updated_at_utc=:n WHERE unit_id=:u AND status='packaged'"
                ),
                {"n": _utc(now), "u": lease.unit_id},
            )
            connection.execute(
                text(
                    "UPDATE smartbi_extraction_unit SET status='acknowledged',lease_owner=NULL,lease_expires_at_utc=NULL,updated_at_utc=:n WHERE unit_id=:u"
                ),
                {"n": _utc(now), "u": lease.unit_id},
            )

    def recover_unit(
        self,
        identity: UnitIdentity,
        owner: str,
        duration: timedelta,
        verifier: Callable[[str], PackageEvidence],
        now: datetime,
    ) -> RecoveryAction:
        """Discover durable evidence first; verify the final path only when confirmation is absent."""
        lease = self.acquire_unit(identity, owner, duration, now)
        if lease is None:
            with self._engine.connect() as connection:
                row = connection.execute(
                    text(
                        "SELECT u.status,EXISTS(SELECT 1 FROM smartbi_extraction_attempt a "
                        "WHERE a.unit_id=u.unit_id AND a.source_effect_state IN ('active','launched','unknown') "
                        "AND NOT EXISTS (SELECT 1 FROM smartbi_source_effect_resolution r "
                        "WHERE r.attempt_id=a.attempt_id AND r.unit_id=a.unit_id "
                        "AND r.source_effect_generation=a.source_effect_generation "
                        "AND a.source_effect_state='unknown' "
                        "AND r.observed_at_utc>=a.source_effect_unknown_at_utc "
                        "AND r.source_resource_id=u.source_resource_id "
                        "AND r.institution_id=u.institution_id "
                        "AND r.business_date=u.business_date "
                        "AND r.reason='process_absence_verified')) "
                        "unresolved FROM smartbi_extraction_unit u WHERE source_resource_id=:s "
                        "AND institution_id=:i AND business_date=:d"
                    ),
                    {
                        "s": identity.source_resource_id,
                        "i": identity.institution_id,
                        "d": identity.business_date,
                    },
                ).one_or_none()
            if row is not None and row.status == "acknowledged":
                return RecoveryAction.ALREADY_ACKNOWLEDGED
            if row is not None and bool(row.unresolved):
                return RecoveryAction.RECOVERY_REQUIRED
            raise LeaseLostError()
        with self._engine.begin() as connection:
            unit = self._lock_lease(connection, lease, now)
            stale_bound_attempts = (
                connection.execute(
                    text(
                        "SELECT attempt_id FROM smartbi_extraction_attempt WHERE unit_id=:u "
                        "AND status='running' AND fencing_token<:f "
                        "AND orphan_candidate_name IS NOT NULL "
                        "AND orphan_volume_id IS NOT NULL AND orphan_object_id IS NOT NULL "
                        "AND orphan_state='pending' ORDER BY attempt_id FOR UPDATE"
                    ),
                    {"u": lease.unit_id, "f": lease.fencing_token},
                )
                .scalars()
                .all()
            )
            if stale_bound_attempts:
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET status='failed',"
                        "safe_error_code='PUBLICATION_INDETERMINATE',finished_at_utc=:n "
                        "WHERE unit_id=:u AND status='running' AND fencing_token<:f "
                        "AND orphan_volume_id IS NOT NULL AND orphan_object_id IS NOT NULL "
                        "AND orphan_state='pending'"
                    ),
                    {"n": _utc(now), "u": lease.unit_id, "f": lease.fencing_token},
                )
            package = (
                connection.execute(
                    text(
                        "SELECT relative_identity,HEX(package_sha256) digest FROM smartbi_package "
                        "WHERE unit_id=:u FOR SHARE"
                    ),
                    {"u": lease.unit_id},
                )
                .mappings()
                .one_or_none()
            )
            if package is not None:
                return RecoveryAction.ALREADY_CONFIRMED
            attempt = (
                connection.execute(
                    text(
                        "SELECT attempt_id,package_candidate_identity,"
                        "HEX(package_candidate_sha256) digest FROM smartbi_extraction_attempt "
                        "WHERE unit_id=:u AND status='extracted' ORDER BY attempt_id DESC LIMIT 1 FOR UPDATE"
                    ),
                    {"u": lease.unit_id},
                )
                .mappings()
                .one_or_none()
            )
            if (
                unit["status"] != "extracted"
                or attempt is None
                or attempt["package_candidate_identity"] is None
            ):
                unresolved_orphan = connection.execute(
                    text(
                        "SELECT 1 FROM smartbi_extraction_attempt WHERE unit_id=:u "
                        "AND orphan_candidate_name IS NOT NULL AND orphan_state IN "
                        "('pending','claimed','deleting','failed') LIMIT 1"
                    ),
                    {"u": lease.unit_id},
                ).scalar_one_or_none()
                if unresolved_orphan is not None:
                    return RecoveryAction.RECOVERY_REQUIRED
                return RecoveryAction.NO_RECOVERY_EVIDENCE
            expected_identity = str(attempt["package_candidate_identity"])
            expected_digest = str(attempt["digest"]).lower()
            attempt_id = int(attempt["attempt_id"])
        evidence = verifier(expected_identity)
        if (
            evidence.relative_identity != expected_identity
            or evidence.package_sha256 != expected_digest
        ):
            raise PackageConflictError()
        self._confirm_recovered_package(lease, attempt_id, evidence, now)
        return RecoveryAction.PACKAGE_CONFIRMED

    def _confirm_recovered_package(
        self, lease: Lease, attempt_id: int, package: PackageEvidence, now: datetime
    ) -> None:
        """Confirm old-fence extraction only from exact durable candidate evidence."""
        with self._engine.begin() as connection:
            self._lock_lease(connection, lease, now)
            attempt = (
                connection.execute(
                    text(
                        "SELECT package_candidate_identity,HEX(package_candidate_sha256) digest "
                        "FROM smartbi_extraction_attempt WHERE unit_id=:u AND attempt_id=:a "
                        "AND status='extracted' FOR UPDATE"
                    ),
                    {"u": lease.unit_id, "a": attempt_id},
                )
                .mappings()
                .one_or_none()
            )
            if (
                attempt is None
                or attempt["package_candidate_identity"] != package.relative_identity
                or str(attempt["digest"]).lower() != package.package_sha256
            ):
                raise PackageConflictError()
            self._confirm_locked(
                connection,
                lease,
                attempt_id,
                package,
                now,
                self._initial_checkpoint_date,
            )

    def claim_orphans(
        self,
        owner: str,
        limit: int,
        duration: timedelta,
        now: datetime,
        *,
        claim_token: str | None = None,
    ) -> tuple[OrphanClaim, ...]:
        if not _SAFE_ID.fullmatch(owner) or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("bounded orphan claim required")
        if claim_token is not None and (
            len(claim_token) > 64 or not _SAFE_ID.fullmatch(claim_token)
        ):
            raise ValueError("safe orphan claim token required")
        expires = now + duration
        token = claim_token or uuid4().hex
        with self._engine.begin() as connection:
            rows = (
                connection.execute(
                    text(
                        "SELECT attempt_id,orphan_candidate_name,orphan_volume_id,orphan_object_id,"
                        "orphan_kind,orphan_location "
                        "FROM smartbi_extraction_attempt WHERE status='failed' "
                        "AND orphan_candidate_name IS NOT NULL "
                        "AND orphan_volume_id IS NOT NULL AND orphan_object_id IS NOT NULL "
                        "AND (orphan_state IN ('pending','failed') OR "
                        "(orphan_state IN ('claimed','deleting') AND orphan_claim_expires_at_utc<=:n)) "
                        "ORDER BY attempt_id LIMIT :lim FOR UPDATE SKIP LOCKED"
                    ),
                    {"n": _utc(now), "lim": limit},
                )
                .mappings()
                .all()
            )
            for row in rows:
                connection.execute(
                    text(
                        "UPDATE smartbi_extraction_attempt SET orphan_state='claimed',"
                        "orphan_claim_owner=:o,orphan_claim_token=:t,"
                        "orphan_claim_expires_at_utc=:e,orphan_updated_at_utc=:n "
                        "WHERE attempt_id=:a"
                    ),
                    {
                        "o": owner,
                        "t": token,
                        "e": _utc(expires),
                        "n": _utc(now),
                        "a": row["attempt_id"],
                    },
                )
            return tuple(
                OrphanClaim(
                    int(row["attempt_id"]),
                    owner,
                    token,
                    _orphan_from_row(row),
                    expires,
                )
                for row in rows
            )

    def inspect_orphan_claims(self, owner: str, token: str) -> tuple[OrphanClaim, ...]:
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    text(
                        "SELECT attempt_id,orphan_candidate_name,orphan_volume_id,"
                        "orphan_object_id,orphan_kind,orphan_location,"
                        "orphan_claim_expires_at_utc "
                        "FROM smartbi_extraction_attempt WHERE orphan_state='claimed' "
                        "AND orphan_claim_owner=:o AND orphan_claim_token=:t ORDER BY attempt_id"
                    ),
                    {"o": owner, "t": token},
                )
                .mappings()
                .all()
            )
        return tuple(
            OrphanClaim(
                int(row["attempt_id"]),
                owner,
                token,
                _orphan_from_row(row),
                row["orphan_claim_expires_at_utc"].replace(tzinfo=timezone.utc),
            )
            for row in rows
        )

    def begin_orphan_deletion(self, claim: OrphanClaim, now: datetime) -> OrphanIdentity:
        with self._engine.begin() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT orphan_candidate_name,orphan_volume_id,orphan_object_id,"
                        "orphan_kind,orphan_location,"
                        "orphan_state,orphan_claim_owner,orphan_claim_token,"
                        "orphan_claim_expires_at_utc "
                        "FROM smartbi_extraction_attempt WHERE attempt_id=:a FOR UPDATE"
                    ),
                    {"a": claim.attempt_id},
                )
                .mappings()
                .one_or_none()
            )
            if (
                row is None
                or row["orphan_state"] != "claimed"
                or row["orphan_claim_owner"] != claim.owner
                or row["orphan_claim_token"] != claim.token
                or row["orphan_claim_expires_at_utc"] <= _utc(now)
            ):
                raise LeaseLostError()
            identity = _orphan_from_row(row)
            if identity != claim.identity:
                raise LeaseLostError()
            connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET orphan_state='deleting',"
                    "orphan_updated_at_utc=:n "
                    "WHERE attempt_id=:a"
                ),
                {"n": _utc(now), "a": claim.attempt_id},
            )
            return identity

    def inspect_orphan_deletion_started(self, claim: OrphanClaim) -> OrphanIdentity | None:
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT orphan_candidate_name,orphan_volume_id,orphan_object_id,"
                        "orphan_kind,orphan_location "
                        "FROM smartbi_extraction_attempt WHERE attempt_id=:a "
                        "AND orphan_state='deleting' AND orphan_claim_owner=:o "
                        "AND orphan_claim_token=:t"
                    ),
                    {"a": claim.attempt_id, "o": claim.owner, "t": claim.token},
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        identity = _orphan_from_row(row)
        return identity if identity == claim.identity else None

    def complete_orphan_deletion(
        self, claim: OrphanClaim, *, deleted: bool, safe_error_code: str | None, now: datetime
    ) -> None:
        if not deleted and (safe_error_code is None or not _SAFE_CODE.fullmatch(safe_error_code)):
            raise ValueError("safe orphan failure code required")
        with self._engine.begin() as connection:
            result = connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET orphan_state=:state,"
                    "orphan_failure_code=:code,orphan_updated_at_utc=:n,"
                    "orphan_claim_expires_at_utc=NULL WHERE attempt_id=:a "
                    "AND orphan_state='deleting' AND orphan_claim_owner=:o "
                    "AND orphan_claim_token=:t"
                ),
                {
                    "state": "reclaimed" if deleted else "failed",
                    "code": safe_error_code,
                    "n": _utc(now),
                    "a": claim.attempt_id,
                    "o": claim.owner,
                    "t": claim.token,
                },
            )
            if result.rowcount != 1:
                raise LeaseLostError()

    def inspect_orphan_deletion_completed(self, claim: OrphanClaim, *, deleted: bool) -> bool:
        with self._engine.connect() as connection:
            state = connection.execute(
                text(
                    "SELECT orphan_state FROM smartbi_extraction_attempt WHERE attempt_id=:a "
                    "AND orphan_claim_owner=:o AND orphan_claim_token=:t"
                ),
                {"a": claim.attempt_id, "o": claim.owner, "t": claim.token},
            ).scalar_one_or_none()
        return state == ("reclaimed" if deleted else "failed")

    def inspect_package_confirmation(
        self, identity: UnitIdentity, package: PackageEvidence
    ) -> bool:
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT u.status,p.relative_identity,HEX(p.package_sha256) digest,"
                        "p.cli_row_count,p.cli_total_rows,p.parsed_row_count,"
                        "p.manifest_raw_row_count,c.confirmed_business_date "
                        "FROM smartbi_extraction_unit u "
                        "JOIN smartbi_package p ON p.unit_id=u.unit_id "
                        "JOIN smartbi_extraction_checkpoint c "
                        "ON c.source_resource_id=u.source_resource_id "
                        "AND c.institution_id=u.institution_id "
                        "WHERE u.source_resource_id=:s AND u.institution_id=:i "
                        "AND u.business_date=:d"
                    ),
                    {
                        "s": identity.source_resource_id,
                        "i": identity.institution_id,
                        "d": identity.business_date,
                    },
                )
                .mappings()
                .one_or_none()
            )
        return bool(
            row is not None
            and row["status"] in {"packaged", "delivered", "acknowledged"}
            and row["relative_identity"] == package.relative_identity
            and str(row["digest"]).lower() == package.package_sha256
            and row["cli_row_count"] == package.cli_row_count
            and row["cli_total_rows"] == package.cli_total_rows
            and row["parsed_row_count"] == package.parsed_row_count
            and row["manifest_raw_row_count"] == package.manifest_raw_row_count
            and row["confirmed_business_date"] >= identity.business_date
        )

    def inspect_acknowledged(self, identity: UnitIdentity) -> bool:
        with self._engine.connect() as connection:
            return bool(
                connection.execute(
                    text(
                        "SELECT status='acknowledged' FROM smartbi_extraction_unit "
                        "WHERE source_resource_id=:s AND institution_id=:i AND business_date=:d"
                    ),
                    {
                        "s": identity.source_resource_id,
                        "i": identity.institution_id,
                        "d": identity.business_date,
                    },
                ).scalar_one_or_none()
            )

    def inspect_recovery(self, identity: UnitIdentity) -> RecoveryAction | None:
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT u.status,p.package_id,EXISTS(SELECT 1 FROM smartbi_extraction_attempt a "
                    "WHERE a.unit_id=u.unit_id AND ((a.source_effect_state IN ('active','launched','unknown') "
                    "AND NOT EXISTS (SELECT 1 FROM smartbi_source_effect_resolution r "
                    "WHERE r.attempt_id=a.attempt_id AND r.unit_id=a.unit_id "
                    "AND r.source_effect_generation=a.source_effect_generation "
                    "AND a.source_effect_state='unknown' "
                    "AND r.observed_at_utc>=a.source_effect_unknown_at_utc "
                    "AND r.source_resource_id=u.source_resource_id "
                    "AND r.institution_id=u.institution_id "
                    "AND r.business_date=u.business_date "
                    "AND r.reason='process_absence_verified')) OR "
                    "a.package_candidate_identity IS NOT NULL OR "
                    "(a.orphan_candidate_name IS NOT NULL AND a.orphan_state IN "
                    "('pending','claimed','deleting','failed')))) recovery_evidence "
                    "FROM smartbi_extraction_unit u "
                    "LEFT JOIN smartbi_package p ON p.unit_id=u.unit_id "
                    "WHERE u.source_resource_id=:s AND u.institution_id=:i "
                    "AND u.business_date=:d"
                ),
                {
                    "s": identity.source_resource_id,
                    "i": identity.institution_id,
                    "d": identity.business_date,
                },
            ).one_or_none()
        if row is None:
            return None
        if row.status == "acknowledged":
            return RecoveryAction.ALREADY_ACKNOWLEDGED
        if row.package_id is not None:
            return RecoveryAction.ALREADY_CONFIRMED
        if row.recovery_evidence:
            return RecoveryAction.RECOVERY_REQUIRED
        return RecoveryAction.NO_RECOVERY_EVIDENCE

    def operational_facts(self, identity: UnitIdentity) -> OperationalFacts:
        transient_codes = (
            "SMARTBI_TIMEOUT",
            "SMARTBI_CONNECTION_RESET",
            "SMARTBI_SOURCE_UNAVAILABLE",
        )
        with self._engine.connect() as connection:
            checkpoint = connection.execute(
                text(
                    "SELECT updated_at_utc FROM smartbi_extraction_checkpoint "
                    "WHERE source_resource_id=:s AND institution_id=:i"
                ),
                {"s": identity.source_resource_id, "i": identity.institution_id},
            ).scalar_one_or_none()
            last_success = connection.execute(
                text(
                    "SELECT MAX(p.confirmed_at_utc) FROM smartbi_package p "
                    "JOIN smartbi_extraction_unit u ON u.unit_id=p.unit_id "
                    "WHERE u.source_resource_id=:s AND u.institution_id=:i"
                ),
                {"s": identity.source_resource_id, "i": identity.institution_id},
            ).scalar_one_or_none()
            recent_attempts = connection.execute(
                text(
                    "SELECT a.status,a.safe_error_code FROM smartbi_extraction_attempt a "
                    "JOIN smartbi_extraction_unit u ON u.unit_id=a.unit_id "
                    "WHERE u.source_resource_id=:s AND u.institution_id=:i "
                    "ORDER BY a.attempt_id DESC"
                ),
                {
                    "s": identity.source_resource_id,
                    "i": identity.institution_id,
                },
            ).all()
        failures = 0
        for status, safe_error_code in recent_attempts:
            if status in {"pending", "running"}:
                continue
            if status != "failed" or safe_error_code not in transient_codes:
                break
            failures += 1
        return OperationalFacts(
            _database_utc(checkpoint),
            _database_utc(last_success),
            int(failures),
        )

    @staticmethod
    def _lock_lease(connection: Connection, lease: Lease, now: datetime) -> RowMapping:
        row = (
            connection.execute(
                text(
                    "SELECT status,lease_owner,lease_expires_at_utc,fencing_token FROM smartbi_extraction_unit WHERE unit_id=:u AND source_resource_id=:s AND institution_id=:i AND business_date=:d FOR UPDATE"
                ),
                {
                    "u": lease.unit_id,
                    "s": lease.identity.source_resource_id,
                    "i": lease.identity.institution_id,
                    "d": lease.identity.business_date,
                },
            )
            .mappings()
            .one_or_none()
        )
        if (
            row is None
            or row["lease_owner"] != lease.owner
            or int(row["fencing_token"]) != lease.fencing_token
            or row["lease_expires_at_utc"] is None
            or row["lease_expires_at_utc"] <= _utc(now)
        ):
            raise LeaseLostError()
        return row


def _inspection_value(value: object | None) -> _Inspection:
    return _Inspection(value is not None, value)


def _normalize_attempt_identity(value: AttemptIdentity | str) -> AttemptIdentity:
    if isinstance(value, AttemptIdentity):
        return value
    return AttemptIdentity(value, value, 1, 1, AttemptKind.SOURCE)


def _orphan_from_row(row: RowMapping) -> OrphanIdentity:
    return OrphanIdentity(
        str(row["orphan_candidate_name"]),
        int(row["orphan_volume_id"]),
        int(row["orphan_object_id"]),
        OrphanKind(str(row["orphan_kind"]))
        if row["orphan_kind"] is not None
        else OrphanKind.RAW_PACKAGE_DIRECTORY,
        OrphanLocation(str(row["orphan_location"]))
        if row["orphan_location"] is not None
        else OrphanLocation.MANAGED_STAGING,
    )


def _inspection_claims(claims: tuple[OrphanClaim, ...]) -> _Inspection:
    return _Inspection(bool(claims), claims)


class ExtractionLedgerService:
    """Bound complete ledger transactions with safe retries and durable outcome inspection."""

    def __init__(
        self,
        repository_factory: Callable[[], _ExtractionLedgerRepository],
        *,
        max_attempts: int,
        backoff_seconds: float,
        sleeper: Callable[[float], None],
    ) -> None:
        if type(max_attempts) is not int or not 1 <= max_attempts <= 6:
            raise ValueError("max_attempts must be between 1 and 6")
        if not 0 <= backoff_seconds <= 60:
            raise ValueError("backoff_seconds must be between 0 and 60")
        self._repository_factory = repository_factory
        self._max_attempts = max_attempts
        self._backoff_seconds = float(backoff_seconds)
        self._sleeper = sleeper

    def confirm_package(
        self, lease: Lease, attempt_id: int, package: PackageEvidence, now: datetime
    ) -> None:
        self._execute(
            lambda repository: repository.confirm_package(lease, attempt_id, package, now),
            lambda repository: _Inspection(
                repository.inspect_package_confirmation(lease.identity, package)
            ),
        )

    def acquire_unit(
        self, identity: UnitIdentity, owner: str, duration: timedelta, now: datetime
    ) -> Lease | None:
        expires = now + duration
        return self._execute(
            lambda repository: repository.acquire_unit(identity, owner, duration, now),
            lambda repository: _inspection_value(
                repository.inspect_acquire_unit(identity, owner, expires)
            ),
        )  # type: ignore[return-value]

    def start_attempt(self, lease: Lease, run_id: AttemptIdentity | str, now: datetime) -> int:
        return self._execute(
            lambda repository: repository.start_attempt(lease, run_id, now),
            lambda repository: _inspection_value(repository.inspect_start_attempt(lease, run_id)),
        )  # type: ignore[return-value]

    def renew_unit(self, lease: Lease, duration: timedelta, now: datetime) -> Lease:
        expires = now + duration
        renewed = self._execute(
            lambda repository: repository.renew_unit(lease, duration, now),
            lambda repository: _inspection_value(repository.inspect_renew_unit(lease, expires)),
        )
        if not isinstance(renewed, Lease):
            raise LeaseLostError()
        return renewed

    def mark_source_effect_active(self, lease: Lease, attempt_id: int, now: datetime) -> int:
        result = self._execute(
            lambda repository: repository.mark_source_effect_active(lease, attempt_id, now),
            lambda repository: _inspection_value(
                repository.inspect_source_activation(lease, attempt_id, now)
            ),
        )
        if type(result) is not int or result < 1:
            raise LeaseLostError()
        return result

    @contextmanager
    def source_launch_guard(
        self, lease: Lease, attempt_id: int, generation: int, clock: Callable[[], datetime]
    ) -> Iterator[LaunchRecorder]:
        try:
            with self._repository_factory().source_launch_guard(
                lease, attempt_id, generation, clock
            ) as record_launch:
                yield record_launch
        except DBAPIError as error:
            raise_safe_persistence_error(error)

    def mark_source_effect_unknown(self, lease: Lease, attempt_id: int, now: datetime) -> None:
        self._execute(
            lambda repository: repository.mark_source_effect_unknown(lease, attempt_id, now),
            lambda repository: _Inspection(
                repository.inspect_source_effect(attempt_id) is SourceEffectState.UNKNOWN
            ),
        )

    def mark_source_effect_stopped(self, lease: Lease, attempt_id: int, now: datetime) -> None:
        self._execute(
            lambda repository: repository.mark_source_effect_stopped(lease, attempt_id, now),
            lambda repository: _Inspection(
                repository.inspect_source_effect(attempt_id) is SourceEffectState.STOPPED
            ),
        )

    def record_attempt(
        self, lease: Lease, attempt_id: int, outcome: AttemptOutcome, now: datetime
    ) -> None:
        self._execute(
            lambda repository: repository.record_attempt(lease, attempt_id, outcome, now),
            lambda repository: _Inspection(
                repository.inspect_record_attempt(lease, attempt_id, outcome)
            ),
        )

    def record_publication_evidence(
        self,
        lease: Lease,
        attempt_id: int,
        now: datetime,
        *,
        package: PackageEvidence | None = None,
        orphan: OrphanIdentity | None = None,
    ) -> None:
        self._execute(
            lambda repository: repository.record_publication_evidence(
                lease, attempt_id, now, package=package, orphan=orphan
            ),
            lambda repository: _Inspection(
                repository.inspect_publication_evidence(
                    lease, attempt_id, package=package, orphan=orphan
                )
            ),
        )

    def reserve_publication_candidate(
        self,
        lease: Lease,
        attempt_id: int,
        reservation: PublicationReservation,
        now: datetime,
    ) -> None:
        self._execute(
            lambda repository: repository.reserve_publication_candidate(
                lease, attempt_id, reservation, now
            ),
            lambda repository: _Inspection(
                repository.inspect_publication_reservation(lease, attempt_id, reservation)
            ),
        )

    def recover_unit(
        self,
        identity: UnitIdentity,
        owner: str,
        duration: timedelta,
        verifier: Callable[[str], PackageEvidence],
        now: datetime,
    ) -> RecoveryAction:
        return self._execute(
            lambda repository: repository.recover_unit(identity, owner, duration, verifier, now),
            lambda repository: _inspection_value(repository.inspect_recovery(identity)),
        )  # type: ignore[return-value]

    def operational_facts(self, identity: UnitIdentity) -> OperationalFacts:
        value = self._execute(
            lambda repository: repository.operational_facts(identity),
            lambda repository: _inspection_value(repository.operational_facts(identity)),
        )
        if not isinstance(value, OperationalFacts):
            raise SafePersistenceError(PersistenceErrorCode.UNKNOWN)
        return value

    def claim_orphans(
        self, owner: str, limit: int, duration: timedelta, now: datetime
    ) -> tuple[OrphanClaim, ...]:
        token = uuid4().hex
        return self._execute(
            lambda repository: repository.claim_orphans(
                owner, limit, duration, now, claim_token=token
            ),
            lambda repository: _inspection_claims(repository.inspect_orphan_claims(owner, token)),
        )  # type: ignore[return-value]

    def reclaim_orphan(
        self,
        claim: OrphanClaim,
        reclaimer: OrphanReclaimer,
        now: datetime,
        *,
        retained_copy_reclaimer: RetainedCopyOrphanReclaimer | None = None,
    ) -> bool:
        identity = self._execute(
            lambda repository: repository.begin_orphan_deletion(claim, now),
            lambda repository: _inspection_value(repository.inspect_orphan_deletion_started(claim)),
        )
        if not isinstance(identity, OrphanIdentity):
            raise SafePersistenceError(PersistenceErrorCode.UNKNOWN)
        try:
            deleted = False
            if identity.location is not OrphanLocation.MANAGED_STAGING:
                raise ValueError("unsupported orphan location")
            if identity.kind is OrphanKind.RAW_PACKAGE_DIRECTORY:
                disposition = reclaimer.reclaim(
                    PackageOrphanIdentity(
                        identity.candidate_name, identity.volume_id, identity.object_id
                    ),
                    claim.token,
                )
                if type(disposition) is not OrphanReclaimDisposition:
                    raise ValueError("typed package reclaim disposition required")
                deleted = disposition is OrphanReclaimDisposition.DELETED
                disposition_value = disposition.value
            elif retained_copy_reclaimer is not None:
                retained_disposition = retained_copy_reclaimer.reclaim(
                    StagingOrphanIdentity(
                        identity.candidate_name, identity.volume_id, identity.object_id
                    ),
                    claim.token,
                )
                if str(retained_disposition) not in {"replaced", "indeterminate"}:
                    raise ValueError("typed retained-copy reclaim disposition required")
                disposition_value = str(retained_disposition)
            else:
                raise ValueError("retained-copy reclaimer required")
        except Exception:
            self._execute(
                lambda repository: repository.complete_orphan_deletion(
                    claim, deleted=False, safe_error_code="ORPHAN_DELETE_FAILED", now=now
                ),
                lambda repository: _Inspection(
                    repository.inspect_orphan_deletion_completed(claim, deleted=False)
                ),
            )
            return False
        failure_code = {
            "replaced": "ORPHAN_REPLACED",
            "indeterminate": "ORPHAN_RETAINED",
        }.get(disposition_value)
        self._execute(
            lambda repository: repository.complete_orphan_deletion(
                claim,
                deleted=deleted,
                safe_error_code=failure_code,
                now=now,
            ),
            lambda repository: _Inspection(
                repository.inspect_orphan_deletion_completed(claim, deleted=deleted)
            ),
        )
        return deleted

    def acknowledge(self, lease: Lease, now: datetime) -> None:
        self._execute(
            lambda repository: repository.acknowledge(lease, now),
            lambda repository: _Inspection(repository.inspect_acknowledged(lease.identity)),
        )

    def run_source(
        self,
        lease: Lease,
        run_id: AttemptIdentity | str,
        now: datetime,
        runner: Callable[[int], object],
    ) -> object:
        """Invoke the source only after durable state authorizes a fenced attempt."""
        attempt_id = self._execute(
            lambda repository: repository.start_attempt(lease, run_id, now),
            lambda repository: _inspection_value(repository.inspect_start_attempt(lease, run_id)),
        )
        if type(attempt_id) is not int:
            raise SafePersistenceError(PersistenceErrorCode.UNKNOWN)
        return runner(attempt_id)

    def _execute(
        self,
        operation: Callable[[_ExtractionLedgerRepository], object],
        inspect_unknown: Callable[[_ExtractionLedgerRepository], _Inspection],
    ) -> object:
        for index in range(self._max_attempts):
            try:
                return operation(self._repository_factory())
            except (SafePersistenceError, DBAPIError) as caught:
                error = (
                    caught
                    if isinstance(caught, SafePersistenceError)
                    else SafePersistenceError(classify_mysql_error(caught).code)
                )
                if error.code is PersistenceErrorCode.CONNECTION_LOST:
                    try:
                        inspection = inspect_unknown(self._repository_factory())
                        if inspection.committed:
                            return inspection.value
                    except (SafePersistenceError, DBAPIError) as inspection_error:
                        inspection_code = (
                            inspection_error.code
                            if isinstance(inspection_error, SafePersistenceError)
                            else classify_mysql_error(inspection_error).code
                        )
                        raise SafePersistenceError(inspection_code) from None
                if (
                    error.code
                    not in {
                        PersistenceErrorCode.DEADLOCK,
                        PersistenceErrorCode.LOCK_TIMEOUT,
                    }
                    and error.code is not PersistenceErrorCode.CONNECTION_LOST
                    or index + 1 >= self._max_attempts
                ):
                    raise SafePersistenceError(error.code) from None
                self._sleeper(min(self._backoff_seconds * (index + 1), 60.0))
        raise SafePersistenceError(PersistenceErrorCode.UNKNOWN)


def create_mysql_extraction_ledger(
    engine: Engine,
    *,
    initial_checkpoint_date: date,
    max_attempts: int,
    backoff_seconds: float,
    sleeper: Callable[[float], None],
) -> ExtractionLedgerService:
    """Assemble the public MySQL ledger boundary without exposing its repository."""
    return ExtractionLedgerService(
        lambda: _ExtractionLedgerRepository(
            engine, initial_checkpoint_date=initial_checkpoint_date
        ),
        max_attempts=max_attempts,
        backoff_seconds=backoff_seconds,
        sleeper=sleeper,
    )
