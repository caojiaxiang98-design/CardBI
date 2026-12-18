"""Operator-only append-only adjudication for unresolved SmartBI source effects."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import re

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from cardbi.connector.smartbi.ledger import UnitIdentity
from cardbi.persistence.errors import (
    PersistenceErrorCode,
    classify_mysql_error,
    raise_safe_persistence_error,
)


_OPERATOR_IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.@_-]{2,127}$")
_EVIDENCE_REFERENCE = re.compile(
    r"^urn:cardbi:process-absence:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_EVIDENCE_AGE = timedelta(hours=24)


class ResolutionReason(StrEnum):
    PROCESS_ABSENCE_VERIFIED = "process_absence_verified"


@dataclass(frozen=True, slots=True)
class ProcessAbsenceEvidence:
    identity: UnitIdentity
    unit_id: int
    attempt_id: int
    source_effect_generation: int
    operator_identity: str
    evidence_reference: str
    evidence_sha256: str
    observed_at_utc: datetime
    reason: ResolutionReason

    def __post_init__(self) -> None:
        if type(self.identity) is not UnitIdentity:
            raise TypeError("unit identity required")
        if type(self.unit_id) is not int or self.unit_id <= 0:
            raise ValueError("positive unit identity required")
        if type(self.attempt_id) is not int or self.attempt_id <= 0:
            raise ValueError("positive attempt identity required")
        if type(self.source_effect_generation) is not int or self.source_effect_generation <= 0:
            raise ValueError("positive source effect generation required")
        if _OPERATOR_IDENTITY.fullmatch(self.operator_identity) is None:
            raise ValueError("canonical operator identity required")
        if _EVIDENCE_REFERENCE.fullmatch(self.evidence_reference) is None:
            raise ValueError("canonical evidence reference required")
        if _SHA256.fullmatch(self.evidence_sha256) is None:
            raise ValueError("lowercase SHA-256 required")
        if self.observed_at_utc.tzinfo is None or self.observed_at_utc.utcoffset() != timedelta(0):
            raise ValueError("UTC observation required")
        if type(self.reason) is not ResolutionReason:
            raise TypeError("typed resolution reason required")


class SourceEffectResolutionOperator:
    """Persist independently attributable evidence without mutating collector state."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def record(self, evidence: ProcessAbsenceEvidence, now: datetime) -> None:
        if type(evidence) is not ProcessAbsenceEvidence:
            raise TypeError("process absence evidence required")
        now_db = _utc(now)
        observed = _utc(evidence.observed_at_utc)
        if observed > now_db or now_db - observed > _MAX_EVIDENCE_AGE:
            raise ValueError("process absence evidence is outside the accepted UTC window")
        database_actor: str | None = None
        try:
            with self._engine.begin() as connection:
                database_actor = str(connection.exec_driver_sql("SELECT USER()").scalar_one())
                connection.execute(
                    text(
                        "CALL record_smartbi_source_effect_resolution "
                        "(:a,:u,:g,:s,:i,:d,:o,:r,:h,:observed,:reason,:created)"
                    ),
                    {
                        "a": evidence.attempt_id,
                        "u": evidence.unit_id,
                        "g": evidence.source_effect_generation,
                        "s": evidence.identity.source_resource_id,
                        "i": evidence.identity.institution_id,
                        "d": evidence.identity.business_date,
                        "o": evidence.operator_identity,
                        "r": evidence.evidence_reference,
                        "h": evidence.evidence_sha256,
                        "observed": observed,
                        "reason": evidence.reason.value,
                        "created": now_db,
                    },
                )
        except DBAPIError as error:
            classification = classify_mysql_error(error)
            if classification.code not in {
                PersistenceErrorCode.DEADLOCK,
                PersistenceErrorCode.LOCK_TIMEOUT,
                PersistenceErrorCode.CONNECTION_LOST,
            }:
                raise_safe_persistence_error(error)
            try:
                if database_actor is not None and self._inspect(evidence, now_db, database_actor):
                    return
            except DBAPIError:
                pass
            raise_safe_persistence_error(error)

    def _inspect(
        self, evidence: ProcessAbsenceEvidence, created_at: datetime, database_actor: str
    ) -> bool:
        with self._engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT unit_id,attempt_id,source_effect_generation,database_actor,"
                    "source_resource_id,institution_id,business_date,operator_identity,"
                    "evidence_reference,evidence_sha256,observed_at_utc,reason,created_at_utc "
                    "FROM smartbi_source_effect_resolution WHERE attempt_id=:a "
                    "AND source_effect_generation=:g"
                ),
                {"a": evidence.attempt_id, "g": evidence.source_effect_generation},
            ).one_or_none()
        return row == (
            evidence.unit_id,
            evidence.attempt_id,
            evidence.source_effect_generation,
            database_actor,
            evidence.identity.source_resource_id,
            evidence.identity.institution_id,
            evidence.identity.business_date,
            evidence.operator_identity,
            evidence.evidence_reference,
            evidence.evidence_sha256,
            _utc(evidence.observed_at_utc),
            evidence.reason.value,
            created_at,
        )


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("timezone-aware UTC datetime required")
    return value.astimezone(timezone.utc).replace(tzinfo=None)
