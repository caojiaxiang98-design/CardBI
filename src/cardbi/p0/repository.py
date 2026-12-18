"""Durable P0 campaign controls over authoritative Round 1/2 evidence.

Derived unit-state precedence is ``input_committed`` > ``raw_complete`` >
``unresolved`` > ``failed`` > ``source_attempted`` > ``not_attempted``.
Only foreign-key identities and monotonic campaign controls are stored here;
source, package, and input statuses remain authoritative in their owning tables.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import StrEnum
import secrets
import time
from typing import TypeVar, cast, overload

from sqlalchemy import Connection, Engine, RowMapping, text
from sqlalchemy.exc import DBAPIError

from cardbi.contracts import BatchIdentity
from cardbi.p0.contract import P0CampaignManifest, P0Unit
from cardbi.p0.binding import (
    P0CapabilityBinding,
    BINDING_SELECT,
    BINDING_PARAMETERS,
    binding_from_row,
)
from cardbi.persistence.errors import PersistenceErrorCode, classify_mysql_error
from cardbi.persistence.models import P0RawInputEvidence
from cardbi.persistence.repository import CommitEvidence, MySqlInputCommitRepository


class P0EvidenceState(StrEnum):
    """Evidence-derived P0 unit states in documented precedence order."""

    NOT_ATTEMPTED = "not_attempted"
    SOURCE_ATTEMPTED = "source_attempted"
    RAW_COMPLETE = "raw_complete"
    INPUT_COMMITTED = "input_committed"
    FAILED = "failed"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True, repr=False)
class P0ManagedRawInputEvidence(P0RawInputEvidence):
    """P0-owned extension; shared ingestion contracts remain unchanged."""

    managed_binding: P0CapabilityBinding | None
    cli_artifact_sha256: str
    cli_version: str


class P0CampaignError(RuntimeError):
    """Safe base error for campaign persistence."""


class P0CampaignConflictError(P0CampaignError):
    """Existing immutable campaign evidence contradicts the requested operation."""


class P0CampaignIntegrityError(P0CampaignError):
    """Authoritative source/input evidence is incomplete or contradictory."""


class P0CampaignStoppedError(P0CampaignError):
    """A prior non-committed attempted unit stops automatic dispatch."""


class P0CampaignNotFoundError(P0CampaignError):
    """The requested frozen campaign does not exist."""


@dataclass(frozen=True, slots=True)
class P0UnitEvidence:
    """One frozen unit plus immutable authoritative-evidence references."""

    ordinal: int
    source_resource_id: str
    source_alias: str
    institution_id: str
    institution_name: str
    business_date: date
    control_state: str
    formal_launch_consumed: bool
    smartbi_unit_id: int | None
    smartbi_attempt_id: int | None
    smartbi_package_id: int | None
    intent_token: str | None
    cli_row_count: int | None
    cli_total_rows: int | None
    parsed_row_count: int | None
    manifest_raw_row_count: int | None
    input_version_id: str | None
    state: P0EvidenceState


@dataclass(frozen=True, slots=True)
class P0CampaignEvidence:
    """Frozen manifest identity and ordered durable unit evidence."""

    campaign_id: str
    manifest_sha256: str
    units: tuple[P0UnitEvidence, ...]


@dataclass(frozen=True, slots=True)
class P0DispatchAuthorization:
    """Current database authority for exactly one later unattempted unit."""

    ordinal: int
    approval_token: str
    attestation_sha256: str
    readiness_sha256: str


@dataclass(frozen=True, slots=True)
class P0ExecutionIntent:
    """Unique, append-only intent for one campaign unit."""

    intent_token: str
    campaign_id: str
    ordinal: int
    manifest_sha256: str
    approval_token: str
    readiness_sha256: str
    source_resource_id: str
    source_alias: str
    institution_id: str
    business_date: date
    source_start_date: date
    source_end_date: date
    source_limit: int | None
    cli_artifact_sha256: str
    cli_version: str
    created_at_utc: datetime
    managed_binding: P0CapabilityBinding | None = None

    def __post_init__(self) -> None:
        for name in (
            "intent_token",
            "manifest_sha256",
            "approval_token",
            "readiness_sha256",
            "cli_artifact_sha256",
        ):
            _require_digest(name, cast(str, getattr(self, name)))


@dataclass(frozen=True, slots=True)
class P0ContinuationDecision:
    """Operator-authored append-only permission for a later unattempted unit."""

    continuation_token: str
    campaign_id: str
    manifest_sha256: str
    affected_ordinal: int
    target_ordinal: int
    actor: str
    classified_cause: str
    evidence_sha256: str
    scope_assessment: str
    renewed_readiness_sha256: str
    approval_token: str
    created_at_utc: datetime

    def __post_init__(self) -> None:
        for name in (
            "continuation_token",
            "manifest_sha256",
            "evidence_sha256",
            "renewed_readiness_sha256",
            "approval_token",
        ):
            _require_digest(name, cast(str, getattr(self, name)))
        _require_text("campaign_id", self.campaign_id)
        _require_text("actor", self.actor)
        _require_text("classified_cause", self.classified_cause)
        _require_text("scope_assessment", self.scope_assessment)
        if type(self.affected_ordinal) is not int or type(self.target_ordinal) is not int:
            raise TypeError("continuation ordinals must be integers")
        _utc_naive(self.created_at_utc)


@dataclass(frozen=True, slots=True)
class _Census:
    smartbi_unit_id: int | None
    smartbi_attempt_id: int | None
    smartbi_package_id: int | None
    input_version_id: bytes | None

    @property
    def consumed(self) -> bool:
        return self.smartbi_attempt_id is not None

    @property
    def control_state(self) -> str:
        if self.input_version_id is not None:
            return "complete"
        if self.consumed:
            return "halted"
        return "registered"


_T = TypeVar("_T")

P0_NEXT_UNIT_SQL = (
    "SELECT ordinal,source_resource_id,institution_id,business_date FROM p0_campaign_unit "
    "WHERE campaign_id=:campaign COLLATE utf8mb4_0900_bin AND control_state='registered' "
    "ORDER BY ordinal LIMIT 1"
)
P0_ATTEMPT_CENSUS_SQL = (
    "SELECT attempt_id,source_run_id,source_attempt,retry_ordinal,attempt_kind,"
    "status,source_effect_state "
    "FROM smartbi_extraction_attempt WHERE unit_id=:unit ORDER BY attempt_id"
)
P0_PACKAGE_CENSUS_SQL = (
    "SELECT package_id,attempt_id,relative_identity,package_sha256,"
    "cli_row_count,cli_total_rows,parsed_row_count,manifest_raw_row_count "
    "FROM smartbi_package WHERE unit_id=:unit ORDER BY package_id"
)
P0_INPUT_LINEAGE_SQL = (
    "SELECT iv.input_version_id,iv.raw_sha256,iv.run_id,"
    "ib.source_resource_id,ib.institution_id,ib.business_date,ib.status batch_status,"
    "ia.status attempt_status,ia.committed_input_version_id,"
    "p.package_sha256,p.relative_identity,a.source_run_id "
    "FROM input_version iv JOIN ingestion_batch ib ON ib.batch_id=iv.batch_id "
    "JOIN ingestion_attempt ia ON ia.batch_id=iv.batch_id AND ia.run_id=iv.run_id "
    "AND ia.attempt_number=iv.attempt_number "
    "JOIN smartbi_package p ON p.package_id=:package "
    "JOIN smartbi_extraction_attempt a ON a.attempt_id=:attempt "
    "WHERE iv.input_version_id=UNHEX(:input)"
)


class P0CampaignRepository:
    """Persist P0 definitions and references in short retryable transactions."""

    def __init__(
        self,
        engine: Engine,
        *,
        max_attempts: int = 3,
        retry_backoff_seconds: float = 0.01,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        token_factory: Callable[[], str] = lambda: secrets.token_hex(32),
    ) -> None:
        if not isinstance(engine, Engine):
            raise TypeError("engine must be a SQLAlchemy Engine")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 6:
            raise ValueError("max_attempts must be between 1 and 6")
        if type(retry_backoff_seconds) not in (int, float) or not 0 <= retry_backoff_seconds <= 60:
            raise ValueError("retry_backoff_seconds must be between 0 and 60")
        self._engine = engine
        self._max_attempts = max_attempts
        self._retry_backoff_seconds = float(retry_backoff_seconds)
        self._sleeper = sleeper
        self._clock = clock
        self._token_factory = token_factory

    def register(self, manifest: P0CampaignManifest) -> P0CampaignEvidence:
        """Register or census/adopt the exact frozen manifest idempotently."""
        if type(manifest) is not P0CampaignManifest:
            raise TypeError("manifest must be an exact P0CampaignManifest")
        manifest.verify_integrity()

        def operation() -> P0CampaignEvidence:
            with self._engine.begin() as connection:
                self._register(connection, manifest)
                evidence = self._inspect(connection, manifest.campaign_id, current=True)
                if evidence is None:
                    raise P0CampaignIntegrityError("campaign registration is incomplete")
                return evidence

        def recover() -> P0CampaignEvidence | None:
            return self._recover_registration(manifest)

        return self._mutate(operation, recover)

    def inspect(self, campaign_id: str) -> P0CampaignEvidence | None:
        """Inspect one campaign without changing or normalizing source evidence."""
        _require_text("campaign_id", campaign_id)
        try:
            with self._engine.connect() as connection:
                return self._inspect(connection, campaign_id)
        except DBAPIError as error:
            raise P0CampaignIntegrityError(
                f"campaign inspection failed: {classify_mysql_error(error).code.value}"
            ) from None

    def reconcile_source(self, manifest: P0CampaignManifest) -> P0CampaignEvidence:
        """Collector recovery attaches only exact source references, never inputs."""
        manifest.verify_integrity()

        def operation() -> P0CampaignEvidence:
            with self._engine.begin() as connection:
                connection.execute(
                    text("CALL reconcile_p0_runtime_source(:campaign,:manifest)"),
                    {"campaign": manifest.campaign_id, "manifest": manifest.manifest_sha256},
                ).close()
                evidence = self._inspect(connection, manifest.campaign_id, current=True)
                if evidence is None:
                    raise P0CampaignNotFoundError("campaign is missing")
                return evidence

        return self._mutate(operation, operation)

    def reconcile_input(self, manifest: P0CampaignManifest) -> P0CampaignEvidence:
        """Ingestion recovery adopts only committed inputs with exact RAW lineage."""
        manifest.verify_integrity()
        evidence = self.inspect(manifest.campaign_id)
        if evidence is None or evidence.manifest_sha256 != manifest.manifest_sha256:
            raise P0CampaignIntegrityError("input recovery campaign mismatch")
        for unit in evidence.units:
            if unit.smartbi_package_id is None:
                continue
            try:
                with self._engine.connect() as connection:
                    inputs = self._input_rows_by_identity(
                        connection, unit.source_resource_id, unit.institution_id, unit.business_date
                    )
            except DBAPIError:
                raise P0CampaignIntegrityError("input recovery inspection failed") from None
            if len(inputs) > 1:
                raise P0CampaignIntegrityError("multiple input versions contradict P0 evidence")
            if inputs:
                self.attach_input_evidence(
                    manifest.campaign_id,
                    unit.ordinal,
                    manifest.manifest_sha256,
                    cast(bytes, inputs[0]["input_version_id"]).hex(),
                )
        result = self.inspect(manifest.campaign_id)
        if result is None:
            raise P0CampaignIntegrityError("input recovery campaign is missing")
        return result

    def authorize_next(
        self, campaign_id: str, expected_manifest_sha256: str
    ) -> P0DispatchAuthorization | None:
        """Use serialized current DB authorization, including accepted continuation."""

        def operation() -> P0DispatchAuthorization | None:
            with self._engine.begin() as connection:
                result = connection.execute(
                    text("CALL authorize_p0_dispatch(:campaign,:manifest)"),
                    {"campaign": campaign_id, "manifest": expected_manifest_sha256},
                )
                row = result.mappings().one()
                result.close()
                if not row["authorized"]:
                    return None
                return P0DispatchAuthorization(
                    int(row["ordinal"]),
                    str(row["approval_token"]),
                    str(row["attestation_sha256"]),
                    str(row["readiness_sha256"]),
                )

        return self._mutate(operation, operation)

    def create_intent(
        self,
        campaign_id: str,
        expected_manifest_sha256: str,
        *,
        cli_artifact_sha256: str,
        cli_version: str,
        managed_binding: P0CapabilityBinding | None = None,
        expected_ordinal: int | None = None,
        expected_authorization: P0DispatchAuthorization | None = None,
    ) -> P0ExecutionIntent:
        """Re-census Round 2 evidence, then create one exact permanent intent."""
        _require_text("campaign_id", campaign_id)
        _require_digest("expected_manifest_sha256", expected_manifest_sha256)
        _require_digest("cli_artifact_sha256", cli_artifact_sha256)
        _require_text("cli_version", cli_version)
        if type(managed_binding) is not P0CapabilityBinding:
            raise P0CampaignIntegrityError("V2 managed binding required for new intent")
        token = self._new_token()
        created_at = _utc_naive(self._clock())
        known_fact: P0ExecutionIntent | None = None
        fact_confirmed = False
        expected_fact: P0ExecutionIntent | None = None
        if expected_ordinal is not None and (
            type(expected_ordinal) is not int or not 1 <= expected_ordinal <= 14
        ):
            raise ValueError("expected ordinal must be in the frozen scope")
        if (
            expected_authorization is not None
            and expected_authorization.ordinal != expected_ordinal
        ):
            raise P0CampaignIntegrityError("authorization target mismatch")

        def require_approved(connection: Connection, fact: P0ExecutionIntent) -> None:
            if expected_authorization is None:
                return
            attestation = connection.execute(
                text(
                    "SELECT LOWER(HEX(attestation_sha256)) FROM p0_managed_node_approval "
                    "WHERE approval_token=UNHEX(:token) FOR SHARE"
                ),
                {"token": fact.approval_token},
            ).scalar_one_or_none()
            if (
                fact.ordinal != expected_authorization.ordinal
                or fact.approval_token != expected_authorization.approval_token
                or fact.readiness_sha256 != expected_authorization.readiness_sha256
                or attestation != expected_authorization.attestation_sha256
            ):
                raise P0CampaignStoppedError("current readiness approval changed")

        def gate(connection: Connection, fact: P0ExecutionIntent | None) -> RowMapping | None:
            if expected_ordinal is None:
                raise P0CampaignIntegrityError("intent target scope is missing")
            result = connection.execute(
                text(
                    "CALL recover_p0_execution_intent(:token,:campaign,:ordinal,:manifest,"
                    f":cli_artifact,:cli_version,{BINDING_PARAMETERS},:created)"
                    if fact is not None
                    else "CALL create_p0_execution_intent(:token,:campaign,:ordinal,:manifest,"
                    f":cli_artifact,:cli_version,{BINDING_PARAMETERS},:created)"
                ),
                {
                    "token": fact.intent_token if fact is not None else token,
                    "campaign": campaign_id,
                    "ordinal": expected_ordinal,
                    "manifest": expected_manifest_sha256,
                    "cli_artifact": cli_artifact_sha256,
                    "cli_version": cli_version,
                    **managed_binding.mapping(),
                    "created": _utc_naive(fact.created_at_utc) if fact is not None else created_at,
                },
            )
            row = result.mappings().one_or_none()
            result.close()
            return row

        def operation() -> P0ExecutionIntent:
            nonlocal known_fact, fact_confirmed, expected_fact, expected_ordinal
            with self._engine.begin() as connection:
                if expected_ordinal is None:
                    current_ordinal = connection.execute(
                        text(
                            "SELECT ordinal FROM p0_campaign_unit "
                            "WHERE campaign_id=:campaign COLLATE utf8mb4_0900_bin "
                            "AND control_state='registered' ORDER BY ordinal LIMIT 1"
                        ),
                        {"campaign": campaign_id},
                    ).scalar_one_or_none()
                    if current_ordinal is None:
                        raise P0CampaignStoppedError("campaign has no launchable unit")
                    expected_ordinal = int(current_ordinal)
                if known_fact is None:
                    # Immutable discovery only. The exact-token gate below,
                    # never this cached candidate read, grants current authority.
                    candidate_token = connection.execute(
                        text(
                            "SELECT LOWER(HEX(i.intent_token)) FROM p0_execution_intent i "
                            "JOIN p0_campaign_unit u ON u.campaign_id=i.campaign_id "
                            "AND u.ordinal=i.ordinal "
                            "WHERE i.campaign_id=:campaign COLLATE utf8mb4_0900_bin "
                            "AND u.ordinal=:ordinal"
                        ),
                        {"campaign": campaign_id, "ordinal": expected_ordinal},
                    ).scalar_one_or_none()
                    if candidate_token is not None:
                        known_fact = self.inspect_intent(str(candidate_token))
                        if known_fact is None:
                            raise P0CampaignIntegrityError("discovered intent fact is missing")
                        if known_fact.ordinal != expected_ordinal:
                            raise P0CampaignIntegrityError(
                                "discovered intent scope is contradictory"
                            )
                        fact_confirmed = True
                        if expected_fact is not None and known_fact != expected_fact:
                            raise P0CampaignIntegrityError("retried intent scope is contradictory")
                        expected_fact = known_fact
                row = gate(connection, known_fact)
                if row is not None and row["outcome"] == "ready":
                    returned = _intent(row)
                    require_approved(connection, returned)
                    if expected_fact is not None and returned != expected_fact:
                        raise P0CampaignIntegrityError("recovered intent fact is contradictory")
                    known_fact = returned
                    expected_fact = returned
                elif row is None and known_fact is None and expected_fact is not None:
                    # A rolled-back retry must prove the original tuple before
                    # commit; a missing result cannot confirm the same target.
                    raise P0CampaignIntegrityError("retried intent outcome is missing")
            if row is None:
                # Commit first, then inspect only this invocation's immutable fact
                # and pass the same serialized gate. Never select another unit.
                recovered = recover()
                if recovered is None:
                    raise P0CampaignIntegrityError("committed intent outcome is missing")
                return recovered
            if row["outcome"] != "ready":
                raise P0CampaignStoppedError("campaign has attempted or halted evidence")
            assert known_fact is not None
            return known_fact

        def recover() -> P0ExecutionIntent | None:
            nonlocal known_fact, fact_confirmed, expected_fact
            stored = self.inspect_intent(
                known_fact.intent_token if known_fact is not None else token
            )
            if stored is None:
                if fact_confirmed:
                    raise P0CampaignIntegrityError("committed intent fact is missing")
                known_fact = None
                return None
            if expected_ordinal is None or stored.ordinal != expected_ordinal:
                raise P0CampaignIntegrityError("committed intent scope is contradictory")
            evidence = self.inspect(campaign_id)
            if evidence is None or evidence.manifest_sha256 != expected_manifest_sha256:
                raise P0CampaignIntegrityError("committed intent campaign is contradictory")
            target = next((unit for unit in evidence.units if unit.ordinal == stored.ordinal), None)
            if target is None:
                raise P0CampaignIntegrityError("committed intent scope is missing")
            expected = P0ExecutionIntent(
                intent_token=known_fact.intent_token if known_fact is not None else token,
                campaign_id=campaign_id,
                ordinal=target.ordinal,
                manifest_sha256=expected_manifest_sha256,
                approval_token=stored.approval_token,
                readiness_sha256=stored.readiness_sha256,
                source_resource_id=target.source_resource_id,
                source_alias=target.source_alias,
                institution_id=target.institution_id,
                business_date=target.business_date,
                source_start_date=target.business_date,
                source_end_date=target.business_date,
                source_limit=None,
                cli_artifact_sha256=cli_artifact_sha256,
                cli_version=cli_version,
                managed_binding=managed_binding,
                created_at_utc=(
                    known_fact.created_at_utc if known_fact is not None else _utc_aware(created_at)
                ),
            )
            if stored != expected or (expected_fact is not None and stored != expected_fact):
                raise P0CampaignIntegrityError("committed intent fact is contradictory")
            known_fact = stored
            expected_fact = stored
            fact_confirmed = True
            try:
                with self._engine.begin() as connection:
                    row = gate(connection, stored)
                    require_approved(connection, stored)
            except DBAPIError as error:
                if classify_mysql_error(error).retryable:
                    return None
                raise P0CampaignIntegrityError("intent authority recovery failed") from None
            if row is None:
                raise P0CampaignIntegrityError("intent authority recovery outcome is missing")
            if row["outcome"] != "ready":
                raise P0CampaignStoppedError("committed intent is no longer launchable")
            returned = _intent(row)
            if returned != stored:
                raise P0CampaignIntegrityError("recovered intent fact is contradictory")
            return returned

        return self._mutate(operation, recover)

    def inspect_intent(self, intent_token: str) -> P0ExecutionIntent | None:
        """Inspect the exact unique token used for unknown-commit recovery."""
        _require_digest("intent_token", intent_token)
        try:
            with self._engine.connect() as connection:
                row = (
                    connection.execute(
                        text(
                            "SELECT LOWER(HEX(intent_token)) intent_token,campaign_id,ordinal,"
                            "LOWER(HEX(manifest_sha256)) manifest_sha256,source_resource_id,"
                            "LOWER(HEX(approval_token)) approval_token,"
                            "LOWER(HEX(readiness_sha256)) readiness_sha256,"
                            "source_alias,institution_id,business_date,source_start_date,"
                            "source_end_date,source_limit,"
                            "LOWER(HEX(cli_artifact_sha256)) cli_artifact_sha256,"
                            "cli_version," + BINDING_SELECT + "created_at_utc "
                            "FROM p0_execution_intent WHERE intent_token=UNHEX(:token)"
                        ),
                        {"token": intent_token},
                    )
                    .mappings()
                    .one_or_none()
                )
                return _intent(row) if row is not None else None
        except DBAPIError as error:
            raise P0CampaignIntegrityError(
                f"intent inspection failed: {classify_mysql_error(error).code.value}"
            ) from None

    def rebind_intent(
        self,
        campaign_id: str,
        expected_manifest_sha256: str,
        *,
        intent_token: str,
        cli_artifact_sha256: str,
        cli_version: str,
        managed_binding: P0CapabilityBinding,
    ) -> P0ExecutionIntent:
        """Explicit prelaunch rebind; SQL serializes and proves campaign zero effect.

        Rotate the launch token; reuse that new token and timestamp on recovery. A consumed
        attempt, even effect-none, forbids rebind. This never starts the source.
        """
        _require_text("campaign_id", campaign_id)
        _require_digest("manifest", expected_manifest_sha256)
        _require_digest("intent_token", intent_token)
        _require_digest("cli_artifact_sha256", cli_artifact_sha256)
        _require_text("cli_version", cli_version)
        if type(managed_binding) is not P0CapabilityBinding:
            raise P0CampaignIntegrityError("V2 managed binding required")
        created = _utc_naive(self._clock())
        new_token = self._new_token()
        if new_token == intent_token:
            raise P0CampaignIntegrityError("rebind must invalidate the old launch token")

        def recover() -> P0ExecutionIntent | None:
            with self._engine.connect() as connection:
                result = connection.execute(
                    text("CALL inspect_p0_rebound_intent(:token,:campaign,:manifest)"),
                    {
                        "token": new_token,
                        "campaign": campaign_id,
                        "manifest": expected_manifest_sha256,
                    },
                )
                try:
                    row = result.mappings().one_or_none()
                finally:
                    result.close()
            if row is None:
                return None
            fact = _intent(row)
            if fact.campaign_id != campaign_id or fact.manifest_sha256 != expected_manifest_sha256:
                raise P0CampaignIntegrityError("rebind target scope mismatch")
            if (
                fact.managed_binding == managed_binding
                and fact.cli_artifact_sha256 == cli_artifact_sha256
                and fact.cli_version == cli_version
                and _utc_naive(fact.created_at_utc) == created
            ):
                return fact
            return None

        def operation() -> P0ExecutionIntent:
            with self._engine.begin() as connection:
                connection.execute(
                    text(
                        "CALL rebind_p0_execution_intent(:token,:new_token,:campaign,:manifest,:cli_artifact,:cli_version,"
                        f"{BINDING_PARAMETERS},:created)"
                    ),
                    {
                        "token": intent_token,
                        "new_token": new_token,
                        "campaign": campaign_id,
                        "manifest": expected_manifest_sha256,
                        "cli_artifact": cli_artifact_sha256,
                        "cli_version": cli_version,
                        **managed_binding.mapping(),
                        "created": created,
                    },
                ).close()
            fact = recover()
            if fact is None:
                raise P0CampaignIntegrityError("rebind outcome mismatch")
            return fact

        return self._mutate(operation, recover)

    def attach_source_evidence(
        self,
        campaign_id: str,
        ordinal: int,
        expected_manifest_sha256: str,
        *,
        intent_token: str,
        smartbi_unit_id: int,
        smartbi_attempt_id: int | None,
        smartbi_package_id: int | None,
        cli_artifact_sha256: str,
        cli_version: str,
        cli_row_count: int | None,
        cli_total_rows: int | None,
        parsed_row_count: int | None,
        manifest_raw_row_count: int | None,
        managed_binding: P0CapabilityBinding | None = None,
    ) -> P0UnitEvidence:
        """Attach only an exact, internally consistent Round 2 evidence chain."""
        _validate_attachment_inputs(
            campaign_id,
            ordinal,
            expected_manifest_sha256,
            intent_token,
            smartbi_unit_id,
            smartbi_attempt_id,
            smartbi_package_id,
            cli_artifact_sha256,
            cli_version,
            cli_row_count,
            cli_total_rows,
            parsed_row_count,
            manifest_raw_row_count,
        )
        binding_values: dict[str, object] = (
            dict(managed_binding.mapping())
            if managed_binding
            else {name: None for name in P0CapabilityBinding.__dataclass_fields__}
        )

        def operation() -> P0UnitEvidence:
            with self._engine.begin() as connection:
                scope = (
                    connection.execute(
                        text(
                            "SELECT source_resource_id,institution_id,business_date,"
                            "smartbi_unit_id,smartbi_attempt_id,smartbi_package_id,"
                            "LOWER(HEX(intent_token)) intent_token "
                            "FROM p0_campaign_unit WHERE BINARY campaign_id=BINARY :campaign "
                            "AND ordinal=:ordinal"
                        ),
                        {"campaign": campaign_id, "ordinal": ordinal},
                    )
                    .mappings()
                    .one_or_none()
                )
                if scope is None:
                    raise P0CampaignIntegrityError("campaign unit is missing")
                observed = (
                    _int_or_none(scope["smartbi_unit_id"]),
                    _int_or_none(scope["smartbi_attempt_id"]),
                    _int_or_none(scope["smartbi_package_id"]),
                    str(scope["intent_token"]) if scope["intent_token"] is not None else None,
                )
                requested = (
                    smartbi_unit_id,
                    smartbi_attempt_id,
                    smartbi_package_id,
                    intent_token,
                )
                if observed[0] is not None and any(
                    existing is not None and existing != candidate
                    for existing, candidate in zip(observed, requested, strict=True)
                ):
                    raise P0CampaignConflictError("source evidence is immutable")
                locked_source = connection.execute(
                    text(
                        "SELECT unit_id FROM smartbi_extraction_unit WHERE unit_id=:unit "
                        "AND BINARY source_resource_id=BINARY :source "
                        "AND BINARY institution_id=BINARY :institution "
                        "AND business_date=:business_date FOR UPDATE"
                    ),
                    {
                        "unit": smartbi_unit_id,
                        "source": scope["source_resource_id"],
                        "institution": scope["institution_id"],
                        "business_date": scope["business_date"],
                    },
                ).scalar_one_or_none()
                if locked_source is None:
                    raise P0CampaignIntegrityError("source unit identity mismatch")
                unit = self._locked_unit_and_campaign(
                    connection, campaign_id, ordinal, expected_manifest_sha256, current=False
                )
                current = (
                    _int_or_none(unit["smartbi_unit_id"]),
                    _int_or_none(unit["smartbi_attempt_id"]),
                    _int_or_none(unit["smartbi_package_id"]),
                    _hex_or_none(unit["intent_token"]),
                )
                supplied = (
                    smartbi_unit_id,
                    smartbi_attempt_id,
                    smartbi_package_id,
                    intent_token,
                )
                for existing, candidate in zip(current, supplied, strict=True):
                    if existing is not None and existing != candidate:
                        raise P0CampaignConflictError("source evidence is immutable")
                if smartbi_attempt_id is None:
                    raise P0CampaignIntegrityError("source attempt evidence is required")
                intent = self._intent_for_campaign(connection, campaign_id, ordinal, current=True)
                if intent is None or intent.intent_token != intent_token:
                    raise P0CampaignIntegrityError("intent does not bind the campaign unit")
                if (
                    intent.manifest_sha256 != expected_manifest_sha256
                    or intent.source_resource_id != unit["source_resource_id"]
                    or intent.source_alias != unit["source_alias"]
                    or intent.institution_id != unit["institution_id"]
                    or intent.business_date != unit["business_date"]
                    or intent.source_start_date != unit["business_date"]
                    or intent.source_end_date != unit["business_date"]
                    or intent.source_limit is not None
                ):
                    raise P0CampaignIntegrityError("intent scope does not bind the campaign unit")
                if (
                    intent.cli_artifact_sha256 != cli_artifact_sha256
                    or intent.cli_version != cli_version
                    or intent.managed_binding != managed_binding
                ):
                    raise P0CampaignIntegrityError("CLI evidence does not bind the intent")
                row_counts = (
                    cli_row_count,
                    cli_total_rows,
                    parsed_row_count,
                    manifest_raw_row_count,
                )
                if (
                    smartbi_package_id is None and any(value is not None for value in row_counts)
                ) or (
                    smartbi_package_id is not None
                    and (any(value is None for value in row_counts) or len(set(row_counts)) != 1)
                ):
                    raise P0CampaignIntegrityError("completeness evidence does not agree")
                if smartbi_package_id is not None:
                    stored_counts = connection.execute(
                        text(
                            "SELECT cli_row_count,cli_total_rows,parsed_row_count,"
                            "manifest_raw_row_count FROM smartbi_package "
                            "WHERE package_id=:package AND unit_id=:unit AND attempt_id=:attempt"
                        ),
                        {
                            "package": smartbi_package_id,
                            "unit": smartbi_unit_id,
                            "attempt": smartbi_attempt_id,
                        },
                    ).one_or_none()
                    if (
                        stored_counts is None
                        or any(value is None for value in stored_counts)
                        or tuple(stored_counts) != row_counts
                    ):
                        raise P0CampaignIntegrityError(
                            "completeness evidence does not match verified package metadata"
                        )
                result = connection.execute(
                    text(
                        "CALL attach_p0_source_evidence(:campaign,:ordinal,:manifest,:intent,"
                        ":source_unit,:attempt,:package,:cli_artifact,:cli_version,:cli_rows,"
                        f":cli_total,:parsed,:manifest_rows,{BINDING_PARAMETERS},:updated)"
                    ),
                    {
                        "campaign": campaign_id,
                        "ordinal": ordinal,
                        "manifest": expected_manifest_sha256,
                        "intent": intent_token,
                        "source_unit": smartbi_unit_id,
                        "attempt": smartbi_attempt_id,
                        "package": smartbi_package_id,
                        "cli_artifact": cli_artifact_sha256,
                        "cli_version": cli_version,
                        **binding_values,
                        "cli_rows": cli_row_count,
                        "cli_total": cli_total_rows,
                        "parsed": parsed_row_count,
                        "manifest_rows": manifest_raw_row_count,
                        "updated": _utc_naive(self._clock()),
                    },
                )
                result.close()
                return self._unit(connection, campaign_id, ordinal, current=True)

        def recover() -> P0UnitEvidence | None:
            evidence = self.inspect(campaign_id)
            if (
                evidence is None
                or evidence.manifest_sha256 != expected_manifest_sha256
                or ordinal > len(evidence.units)
            ):
                return None
            unit = evidence.units[ordinal - 1]
            intent = self.inspect_intent(intent_token)
            if (
                intent is None
                or intent.campaign_id != campaign_id
                or intent.ordinal != ordinal
                or intent.manifest_sha256 != expected_manifest_sha256
                or intent.source_resource_id != unit.source_resource_id
                or intent.source_alias != unit.source_alias
                or intent.institution_id != unit.institution_id
                or intent.business_date != unit.business_date
                or intent.source_start_date != unit.business_date
                or intent.source_end_date != unit.business_date
                or intent.source_limit is not None
                or intent.cli_artifact_sha256 != cli_artifact_sha256
                or intent.cli_version != cli_version
                or intent.managed_binding != managed_binding
            ):
                return None
            expected = (
                smartbi_unit_id,
                smartbi_attempt_id,
                smartbi_package_id,
                intent_token,
                cli_row_count,
                cli_total_rows,
                parsed_row_count,
                manifest_raw_row_count,
            )
            actual = (
                unit.smartbi_unit_id,
                unit.smartbi_attempt_id,
                unit.smartbi_package_id,
                unit.intent_token,
                unit.cli_row_count,
                unit.cli_total_rows,
                unit.parsed_row_count,
                unit.manifest_raw_row_count,
            )
            expected_state = (
                P0EvidenceState.RAW_COMPLETE
                if smartbi_package_id is not None
                else P0EvidenceState.SOURCE_ATTEMPTED
            )
            return (
                unit
                if actual == expected
                and unit.ordinal == ordinal
                and unit.control_state == "halted"
                and unit.formal_launch_consumed
                and unit.input_version_id is None
                and unit.state is expected_state
                else None
            )

        return self._mutate(operation, recover)

    def resolve_raw_input(
        self, campaign_id: str, ordinal: int, expected_manifest_sha256: str
    ) -> P0RawInputEvidence:
        """Read the exact consumed, stopped, complete RAW chain without source effects."""
        _require_text("campaign_id", campaign_id)
        _require_ordinal(ordinal)
        _require_digest("expected_manifest_sha256", expected_manifest_sha256)
        try:
            with self._engine.connect() as connection:
                unit = self._locked_unit_and_campaign(
                    connection, campaign_id, ordinal, expected_manifest_sha256, current=False
                )
                if any(
                    unit[name] is None
                    for name in (
                        "smartbi_unit_id",
                        "smartbi_attempt_id",
                        "smartbi_package_id",
                        "intent_token",
                    )
                ) or not bool(unit["formal_launch_consumed"]):
                    raise P0CampaignIntegrityError("RAW input requires complete source references")
                census = self._census_by_source_id(
                    connection,
                    unit,
                    int(unit["smartbi_unit_id"]),
                    int(unit["smartbi_attempt_id"]),
                    int(unit["smartbi_package_id"]),
                )
                intent = self._intent_for_campaign(connection, campaign_id, ordinal)
                if intent is None or (
                    intent.intent_token != _hex_or_none(unit["intent_token"])
                    or intent.manifest_sha256 != expected_manifest_sha256
                    or intent.source_resource_id != unit["source_resource_id"]
                    or intent.source_alias != unit["source_alias"]
                    or intent.institution_id != unit["institution_id"]
                    or intent.business_date != unit["business_date"]
                    or intent.source_start_date != unit["business_date"]
                    or intent.source_end_date != unit["business_date"]
                    or intent.source_limit is not None
                ):
                    raise P0CampaignIntegrityError("RAW input intent mismatch")
                row = (
                    connection.execute(
                        text(
                            "SELECT p.relative_identity,p.package_sha256,p.cli_row_count,"
                            "p.cli_total_rows,p.parsed_row_count,p.manifest_raw_row_count,"
                            "a.source_run_id,a.source_effect_state,a.status,"
                            "a.package_candidate_identity,a.package_candidate_sha256 "
                            "FROM smartbi_package p JOIN smartbi_extraction_attempt a "
                            "ON a.attempt_id=p.attempt_id AND a.unit_id=p.unit_id "
                            "WHERE p.package_id=:package AND p.unit_id=:unit AND p.attempt_id=:attempt"
                        ),
                        {
                            "package": unit["smartbi_package_id"],
                            "unit": unit["smartbi_unit_id"],
                            "attempt": unit["smartbi_attempt_id"],
                        },
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None or (
                    row["source_run_id"] != intent.intent_token
                    or row["source_effect_state"] != "stopped"
                    or row["status"] != "extracted"
                    or row["relative_identity"] != row["package_candidate_identity"]
                    or row["package_sha256"] != row["package_candidate_sha256"]
                    or any(
                        row[name] != unit[name]
                        for name in (
                            "cli_row_count",
                            "cli_total_rows",
                            "parsed_row_count",
                            "manifest_raw_row_count",
                        )
                    )
                ):
                    raise P0CampaignIntegrityError("RAW input source chain mismatch")
                attached = _hex_or_none(unit["input_version_id"])
                observed = _hex_or_none(census.input_version_id)
                if attached is not None and attached != observed:
                    raise P0CampaignIntegrityError(
                        "RAW input attachment contradicts input evidence"
                    )
                return P0ManagedRawInputEvidence(
                    campaign_id,
                    expected_manifest_sha256,
                    ordinal,
                    BatchIdentity(
                        str(unit["source_resource_id"]),
                        str(unit["institution_id"]),
                        cast(date, unit["business_date"]),
                    ),
                    str(unit["source_alias"]),
                    str(unit["institution_name"]),
                    intent.intent_token,
                    int(unit["smartbi_unit_id"]),
                    int(unit["smartbi_attempt_id"]),
                    int(unit["smartbi_package_id"]),
                    str(row["relative_identity"]),
                    cast(bytes, row["package_sha256"]).hex(),
                    int(row["cli_row_count"]),
                    int(row["cli_total_rows"]),
                    int(row["parsed_row_count"]),
                    int(row["manifest_raw_row_count"]),
                    observed,
                    intent.managed_binding,
                    intent.cli_artifact_sha256,
                    intent.cli_version,
                )
        except DBAPIError:
            raise P0CampaignIntegrityError("RAW input inspection failed") from None

    def inspect_input_commit(self, input_version_id: str) -> CommitEvidence:
        """Reuse the input repository's full ledger/membership reconciliation."""
        _require_digest("input_version_id", input_version_id)
        try:
            with self._engine.connect() as connection:
                return MySqlInputCommitRepository(connection).inspect_commit(input_version_id)
        except DBAPIError:
            raise P0CampaignIntegrityError("input commit inspection failed") from None

    def inspect_input_attachment(
        self, campaign_id: str, ordinal: int, input_version_id: str
    ) -> P0UnitEvidence | None:
        """Inspect exactly this tuple; contradictory or partial evidence is an error."""
        _require_text("campaign_id", campaign_id)
        _require_ordinal(ordinal)
        _require_digest("input_version_id", input_version_id)
        evidence = self.inspect(campaign_id)
        if evidence is None or ordinal > len(evidence.units):
            raise P0CampaignNotFoundError("campaign unit is missing")
        unit = evidence.units[ordinal - 1]
        if unit.input_version_id is None:
            return None
        if unit.input_version_id != input_version_id:
            raise P0CampaignConflictError("input evidence is immutable")
        if not self.inspect_input_commit(input_version_id).is_fully_committed:
            raise P0CampaignIntegrityError("input attachment is only partially committed")
        recovered = self._recover_input_attachment(
            campaign_id, ordinal, evidence.manifest_sha256, input_version_id
        )
        if recovered is None:
            raise P0CampaignIntegrityError("input attachment is incomplete")
        return recovered

    @overload
    def attach_input_evidence(
        self, campaign_id: str, ordinal: int, expected_manifest_sha256: str, /
    ) -> P0UnitEvidence: ...

    @overload
    def attach_input_evidence(
        self,
        campaign_id: str,
        ordinal: int,
        expected_manifest_sha256: str,
        input_version_id: str,
    ) -> P0UnitEvidence: ...

    def attach_input_evidence(
        self,
        campaign_id: str,
        ordinal: int,
        expected_manifest_sha256: str | None = None,
        input_version_id: str | None = None,
    ) -> P0UnitEvidence:
        """Attach one fully committed input version matching the exact RAW chain."""
        _require_text("campaign_id", campaign_id)
        _require_ordinal(ordinal)
        # Preserve legacy four-argument calls; the Task 4 interface takes three.
        if input_version_id is None:
            input_version_id = expected_manifest_sha256
            expected_manifest_sha256 = None
        if expected_manifest_sha256 is None:
            evidence = self.inspect(campaign_id)
            if evidence is None:
                raise P0CampaignNotFoundError("campaign is missing")
            expected_manifest_sha256 = evidence.manifest_sha256
        if input_version_id is None:
            raise ValueError("input_version_id is required")
        _require_digest("expected_manifest_sha256", expected_manifest_sha256)
        _require_digest("input_version_id", input_version_id)
        # Conflict takes precedence over absent/partial evidence of another ID.
        existing = self.inspect(campaign_id)
        if existing is not None and ordinal <= len(existing.units):
            bound = existing.units[ordinal - 1].input_version_id
            if bound is not None and bound != input_version_id:
                raise P0CampaignConflictError("input evidence is immutable")
        if not self.inspect_input_commit(input_version_id).is_fully_committed:
            raise P0CampaignIntegrityError("input attachment requires a fully committed input")
        input_id = input_version_id
        manifest_id = expected_manifest_sha256

        def operation() -> P0UnitEvidence:
            with self._engine.begin() as connection:
                unit = self._locked_unit_and_campaign(
                    connection, campaign_id, ordinal, manifest_id, current=False
                )
                existing = _hex_or_none(unit["input_version_id"])
                if existing is not None and existing != input_id:
                    raise P0CampaignConflictError("input evidence is immutable")
                self._validate_input_binding(connection, unit, input_id)
                result = connection.execute(
                    text(
                        "CALL attach_p0_input_evidence(:campaign,:ordinal,:manifest,"
                        ":input,:updated)"
                    ),
                    {
                        "input": input_id,
                        "manifest": manifest_id,
                        "updated": _utc_naive(self._clock()),
                        "campaign": campaign_id,
                        "ordinal": ordinal,
                    },
                )
                result.close()
                return self._unit(connection, campaign_id, ordinal, current=True)

        def recover() -> P0UnitEvidence | None:
            return self._recover_input_attachment(
                campaign_id,
                ordinal,
                manifest_id,
                input_id,
            )

        return self._mutate(operation, recover)

    def record_continuation(self, decision: P0ContinuationDecision) -> P0ContinuationDecision:
        """Append one operator decision through the definer procedure only."""
        if type(decision) is not P0ContinuationDecision:
            raise TypeError("decision must be an exact P0ContinuationDecision")
        decision.__post_init__()

        def append() -> P0ContinuationDecision:
            with self._engine.begin() as connection:
                result = connection.execute(
                    text(
                        "CALL record_p0_continuation(:token,:campaign,:manifest,:affected,"
                        ":target,:actor,:cause,:evidence,:scope,:readiness,:approval,:created)"
                    ),
                    {
                        "token": decision.continuation_token,
                        "campaign": decision.campaign_id,
                        "manifest": decision.manifest_sha256,
                        "affected": decision.affected_ordinal,
                        "target": decision.target_ordinal,
                        "actor": decision.actor,
                        "cause": decision.classified_cause,
                        "evidence": decision.evidence_sha256,
                        "scope": decision.scope_assessment,
                        "readiness": decision.renewed_readiness_sha256,
                        "approval": decision.approval_token,
                        "created": _utc_naive(decision.created_at_utc),
                    },
                )
                row = result.mappings().one_or_none()
                result.close()
                stored = (
                    _continuation(row)
                    if row is not None
                    else self._find_continuation(connection, decision)
                )
                if stored is None:
                    raise P0CampaignIntegrityError("continuation outcome is missing")
                if stored != decision:
                    raise P0CampaignConflictError("continuation token is immutable")
                return stored

        def operation() -> P0ContinuationDecision:
            try:
                return append()
            except DBAPIError as error:
                # Translate only this routine's explicit conflict rejection;
                # generic duplicate-key failures remain hard persistence errors.
                if error.orig is not None and error.orig.args[0] == 1644:
                    stored = self._inspect_continuation_external(decision)
                    if stored is not None and stored != decision:
                        raise P0CampaignConflictError("continuation token is immutable") from None
                raise

        def recover() -> P0ContinuationDecision | None:
            stored = self._inspect_continuation_external(decision)
            return stored if stored == decision else None

        return self._mutate(operation, recover)

    def _register(self, connection: Connection, manifest: P0CampaignManifest) -> None:
        # Lock all source identities before units/campaign. Only the constrained
        # definer boundary may extend an existing registration's evidence.
        self._reconcile_registration(connection, manifest)
        existing = (
            connection.execute(
                text(
                    "SELECT contract_version,LOWER(HEX(manifest_sha256)) manifest_sha256,"
                    "timezone,source_timestamp_semantics,created_at_utc,created_by "
                    "FROM p0_campaign WHERE campaign_id=:campaign FOR SHARE"
                ),
                {"campaign": manifest.campaign_id},
            )
            .mappings()
            .one_or_none()
        )
        if existing is None:
            connection.execute(
                text(
                    "INSERT INTO p0_campaign "
                    "(campaign_id,contract_version,manifest_sha256,timezone,"
                    "source_timestamp_semantics,created_at_utc,created_by,registered_at_utc) "
                    "VALUES (:campaign,:version,UNHEX(:manifest),:timezone,:semantics,"
                    ":created,:created_by,:registered)"
                ),
                {
                    "campaign": manifest.campaign_id,
                    "version": manifest.contract_version,
                    "manifest": manifest.manifest_sha256,
                    "timezone": manifest.timezone,
                    "semantics": manifest.source_timestamp_semantics,
                    "created": _utc_naive(manifest.created_at_utc),
                    "created_by": manifest.created_by,
                    "registered": _utc_naive(self._clock()),
                },
            )
        else:
            frozen = (
                int(existing["contract_version"]),
                str(existing["manifest_sha256"]),
                str(existing["timezone"]),
                str(existing["source_timestamp_semantics"]),
                cast(datetime, existing["created_at_utc"]),
                str(existing["created_by"]),
            )
            expected = (
                manifest.contract_version,
                manifest.manifest_sha256,
                manifest.timezone,
                manifest.source_timestamp_semantics,
                _utc_naive(manifest.created_at_utc),
                manifest.created_by,
            )
            if frozen != expected:
                raise P0CampaignConflictError("registered manifest is immutable")

        for unit in manifest.units:
            row = (
                connection.execute(
                    text(
                        "SELECT * FROM p0_campaign_unit "
                        "WHERE campaign_id=:campaign AND ordinal=:ordinal FOR SHARE"
                    ),
                    {"campaign": manifest.campaign_id, "ordinal": unit.ordinal},
                )
                .mappings()
                .one_or_none()
            )
            values = self._unit_values(manifest, unit, _Census(None, None, None, None))
            if row is None:
                connection.execute(
                    text(
                        "INSERT INTO p0_campaign_unit "
                        "(campaign_id,ordinal,source_resource_id,source_alias,institution_id,"
                        "institution_name,business_date,source_limit,control_state,"
                        "formal_launch_consumed,smartbi_unit_id,smartbi_attempt_id,"
                        "smartbi_package_id,input_version_id,created_at_utc,updated_at_utc) "
                        "VALUES (:campaign,:ordinal,:source,:alias,:institution,:name,"
                        ":business_date,NULL,:state,:consumed,:source_unit,:attempt,:package,"
                        ":input,:now,:now)"
                    ),
                    values,
                )
            else:
                self._verify_frozen_unit(row, values)
        count = connection.execute(
            text("SELECT COUNT(*) FROM p0_campaign_unit WHERE campaign_id=:campaign FOR SHARE"),
            {"campaign": manifest.campaign_id},
        ).scalar_one()
        if int(count) != len(manifest.units):
            raise P0CampaignConflictError("registered campaign has unexpected units")
        if existing is None:
            # Initial source locks remain held through parent/unit insertion.
            # Reject any pre-existing chain without an exact committed intent.
            self._reconcile_registration(connection, manifest)

    @staticmethod
    def _reconcile_registration(connection: Connection, manifest: P0CampaignManifest) -> None:
        try:
            connection.execute(
                text("CALL reconcile_p0_registration_evidence(:campaign,:manifest)"),
                {"campaign": manifest.campaign_id, "manifest": manifest.manifest_sha256},
            ).close()
        except DBAPIError as error:
            if error.orig is not None and error.orig.args == (
                1644,
                "P0 registration manifest mismatch",
            ):
                raise P0CampaignConflictError("registered manifest is immutable") from None
            if error.orig is not None and error.orig.args == (
                1644,
                "P0 registration intent missing",
            ):
                raise P0CampaignIntegrityError(
                    "preexisting evidence has no exact P0 intent"
                ) from None
            raise

    def _recover_registration(self, manifest: P0CampaignManifest) -> P0CampaignEvidence | None:
        try:
            with self._engine.begin() as connection:
                # Unknown commit recovery must replay the same constrained,
                # idempotent reconciliation. A read-only cache check can return
                # stale registration evidence after a before-commit rollback.
                self._register(connection, manifest)
                evidence = self._inspect(connection, manifest.campaign_id, current=True)
                if evidence is None:
                    raise P0CampaignIntegrityError("campaign registration is incomplete")
                return evidence
        except DBAPIError:
            return None

    def _recover_input_attachment(
        self,
        campaign_id: str,
        ordinal: int,
        expected_manifest_sha256: str,
        input_version_id: str,
    ) -> P0UnitEvidence | None:
        try:
            with self._engine.connect() as connection:
                unit = self._locked_unit_and_campaign(
                    connection, campaign_id, ordinal, expected_manifest_sha256
                )
                existing = _hex_or_none(unit["input_version_id"])
                if existing is not None and existing != input_version_id:
                    raise P0CampaignConflictError("input evidence is immutable")
                if existing is None:
                    return None
                self._validate_input_binding(connection, unit, input_version_id)
                recovered = self._unit(connection, campaign_id, ordinal)
                return (
                    recovered
                    if recovered.control_state == "complete"
                    and recovered.formal_launch_consumed
                    and recovered.state is P0EvidenceState.INPUT_COMMITTED
                    else None
                )
        except DBAPIError:
            return None

    def _unit_values(
        self, manifest: P0CampaignManifest, unit: P0Unit, census: _Census
    ) -> dict[str, object]:
        institution_name = next(
            item.name
            for item in manifest.institutions
            if item.institution_id == unit.batch_identity.institution_id
        )
        return {
            "campaign": manifest.campaign_id,
            "ordinal": unit.ordinal,
            "source": unit.batch_identity.source_resource_id,
            "alias": unit.source_alias,
            "institution": unit.batch_identity.institution_id,
            "name": institution_name,
            "business_date": unit.batch_identity.business_date,
            "state": census.control_state,
            "consumed": int(census.consumed),
            "source_unit": census.smartbi_unit_id,
            "attempt": census.smartbi_attempt_id,
            "package": census.smartbi_package_id,
            "input": census.input_version_id,
            "now": _utc_naive(self._clock()),
        }

    def _verify_frozen_unit(self, row: RowMapping, values: dict[str, object]) -> None:
        frozen = (
            str(row["source_resource_id"]),
            str(row["source_alias"]),
            str(row["institution_id"]),
            str(row["institution_name"]),
            cast(date, row["business_date"]),
            row["source_limit"],
        )
        expected = (
            values["source"],
            values["alias"],
            values["institution"],
            values["name"],
            values["business_date"],
            None,
        )
        if frozen != expected:
            raise P0CampaignConflictError("registered unit scope is immutable")

    def _census(self, connection: Connection, unit: P0Unit) -> _Census:
        identity = unit.batch_identity
        source_rows = (
            connection.execute(
                text(
                    "SELECT unit_id FROM smartbi_extraction_unit "
                    "WHERE source_resource_id=:source AND institution_id=:institution "
                    "AND business_date=:business_date"
                ),
                {
                    "source": identity.source_resource_id,
                    "institution": identity.institution_id,
                    "business_date": identity.business_date,
                },
            )
            .scalars()
            .all()
        )
        if len(source_rows) > 1:
            raise P0CampaignIntegrityError("duplicate source units")
        if not source_rows:
            if self._input_rows(connection, unit):
                raise P0CampaignIntegrityError("input evidence has no source unit")
            return _Census(None, None, None, None)
        census = self._census_by_source_id(connection, None, int(source_rows[0]), None, None, unit)
        if (
            not census.consumed
            and census.smartbi_package_id is None
            and census.input_version_id is None
        ):
            return _Census(None, None, None, None)
        return census

    def _census_by_source_id(
        self,
        connection: Connection,
        stored_unit: RowMapping | None,
        smartbi_unit_id: int,
        smartbi_attempt_id: int | None,
        smartbi_package_id: int | None,
        contract_unit: P0Unit | None = None,
        *,
        include_input: bool = True,
    ) -> _Census:
        if contract_unit is None:
            if stored_unit is None:
                raise P0CampaignIntegrityError("unit evidence is missing")
            source = str(stored_unit["source_resource_id"])
            institution = str(stored_unit["institution_id"])
            business_date = cast(date, stored_unit["business_date"])
            alias = str(stored_unit["source_alias"])
        else:
            source = contract_unit.batch_identity.source_resource_id
            institution = contract_unit.batch_identity.institution_id
            business_date = contract_unit.batch_identity.business_date
            alias = contract_unit.source_alias
        source_row = connection.execute(
            text(
                "SELECT unit_id FROM smartbi_extraction_unit WHERE unit_id=:unit "
                "AND BINARY source_resource_id=BINARY :source "
                "AND BINARY institution_id=BINARY :institution "
                "AND business_date=:business_date"
            ),
            {
                "unit": smartbi_unit_id,
                "source": source,
                "institution": institution,
                "business_date": business_date,
            },
        ).scalar_one_or_none()
        if source_row is None:
            raise P0CampaignIntegrityError("source unit identity mismatch")
        attempts = (
            connection.execute(
                text(P0_ATTEMPT_CENSUS_SQL),
                {"unit": smartbi_unit_id},
            )
            .mappings()
            .all()
        )
        if len(attempts) > 1:
            raise P0CampaignIntegrityError("multiple source attempts consume the P0 unit")
        attempt = attempts[0] if attempts else None
        if smartbi_attempt_id is not None and (
            attempt is None or int(attempt["attempt_id"]) != smartbi_attempt_id
        ):
            raise P0CampaignIntegrityError("source attempt reference mismatch")
        if smartbi_attempt_id is None and stored_unit is not None and attempt is not None:
            raise P0CampaignIntegrityError("source attempt reference is omitted")
        if attempt is not None and (
            attempt["attempt_kind"] != "source"
            or int(attempt["source_attempt"] or 0) != 1
            or int(attempt["retry_ordinal"] or 0) != 1
            or not attempt["source_run_id"]
        ):
            raise P0CampaignIntegrityError("source attempt is not the exact P0 attempt")
        packages = (
            connection.execute(
                text(P0_PACKAGE_CENSUS_SQL),
                {"unit": smartbi_unit_id},
            )
            .mappings()
            .all()
        )
        if len(packages) > 1:
            raise P0CampaignIntegrityError("multiple packages contradict P0 evidence")
        package = packages[0] if packages else None
        if smartbi_package_id is not None and (
            package is None or int(package["package_id"]) != smartbi_package_id
        ):
            raise P0CampaignIntegrityError("package reference mismatch")
        if smartbi_package_id is None and stored_unit is not None and package is not None:
            raise P0CampaignIntegrityError("package reference is omitted")
        if package is not None and (
            attempt is None or int(package["attempt_id"]) != int(attempt["attempt_id"])
        ):
            raise P0CampaignIntegrityError("package does not bind the source attempt")
        if package is not None:
            counts = (
                package["cli_row_count"],
                package["cli_total_rows"],
                package["parsed_row_count"],
                package["manifest_raw_row_count"],
            )
            if any(value is None for value in counts) or len(set(counts)) != 1:
                raise P0CampaignIntegrityError("package completeness evidence is not verified")
        input_rows = (
            self._input_rows_by_identity(connection, source, institution, business_date)
            if include_input
            else []
        )
        if len(input_rows) > 1:
            raise P0CampaignIntegrityError("multiple input versions contradict P0 evidence")
        input_id: bytes | None = None
        if input_rows:
            input_row = input_rows[0]
            if package is None or attempt is None:
                raise P0CampaignIntegrityError("input evidence has no complete RAW chain")
            source_run_id = str(attempt["source_run_id"])
            package_identity = str(package["relative_identity"])
            if (
                input_row["batch_status"] != "committed"
                or input_row["attempt_status"] != "committed"
                or input_row["committed_input_version_id"] != input_row["input_version_id"]
                or input_row["raw_sha256"] != package["package_sha256"]
                or input_row["run_id"] != source_run_id
                or package_identity.rsplit("/", 1)[-1] != source_run_id
                or not package_identity.startswith(f"{alias}/")
            ):
                raise P0CampaignIntegrityError("input lineage contradicts source package")
            input_id = cast(bytes, input_row["input_version_id"])
        return _Census(
            smartbi_unit_id,
            int(attempt["attempt_id"]) if attempt is not None else None,
            int(package["package_id"]) if package is not None else None,
            input_id,
        )

    def _input_rows(self, connection: Connection, unit: P0Unit) -> list[RowMapping]:
        identity = unit.batch_identity
        return self._input_rows_by_identity(
            connection,
            identity.source_resource_id,
            identity.institution_id,
            identity.business_date,
        )

    @staticmethod
    def _input_rows_by_identity(
        connection: Connection, source: str, institution: str, business_date: date
    ) -> list[RowMapping]:
        return list(
            connection.execute(
                text(
                    "SELECT iv.input_version_id,iv.raw_sha256,iv.run_id,"
                    "ib.status batch_status,ia.status attempt_status,"
                    "ia.committed_input_version_id "
                    "FROM ingestion_batch ib "
                    "JOIN input_version iv ON iv.batch_id=ib.batch_id "
                    "JOIN ingestion_attempt ia ON ia.batch_id=iv.batch_id "
                    "AND ia.run_id=iv.run_id AND ia.attempt_number=iv.attempt_number "
                    "WHERE BINARY ib.source_resource_id=BINARY :source "
                    "AND BINARY ib.institution_id=BINARY :institution "
                    "AND ib.business_date=:business_date ORDER BY iv.input_version_id"
                ),
                {
                    "source": source,
                    "institution": institution,
                    "business_date": business_date,
                },
            ).mappings()
        )

    def _validate_input_binding(
        self, connection: Connection, unit: RowMapping, input_version_id: str
    ) -> None:
        if (
            unit["smartbi_unit_id"] is None
            or unit["smartbi_attempt_id"] is None
            or unit["smartbi_package_id"] is None
            or not bool(unit["formal_launch_consumed"])
        ):
            raise P0CampaignIntegrityError("input attachment requires complete source evidence")
        row = (
            connection.execute(
                text(P0_INPUT_LINEAGE_SQL),
                {
                    "package": unit["smartbi_package_id"],
                    "attempt": unit["smartbi_attempt_id"],
                    "input": input_version_id,
                },
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise P0CampaignIntegrityError("input version is missing")
        if (
            row["source_resource_id"] != unit["source_resource_id"]
            or row["institution_id"] != unit["institution_id"]
            or row["business_date"] != unit["business_date"]
            or row["batch_status"] != "committed"
            or row["attempt_status"] != "committed"
            or row["committed_input_version_id"] != row["input_version_id"]
            or row["raw_sha256"] != row["package_sha256"]
            or row["run_id"] != row["source_run_id"]
            or str(row["relative_identity"]).rsplit("/", 1)[-1] != row["source_run_id"]
        ):
            raise P0CampaignIntegrityError("input version lineage mismatch")

    def _locked_unit_and_campaign(
        self,
        connection: Connection,
        campaign_id: str,
        ordinal: int,
        manifest_sha256: str,
        *,
        current: bool = True,
    ) -> RowMapping:
        # Runtime callers have SELECT only. Mutation authority and X locks live
        # in the definer attachment routine; these preliminary checks are advisory.
        lock = " FOR SHARE" if current else ""
        unit = (
            connection.execute(
                text(
                    "SELECT * FROM p0_campaign_unit "
                    f"WHERE campaign_id=:campaign AND ordinal=:ordinal{lock}"
                ),
                {"campaign": campaign_id, "ordinal": ordinal},
            )
            .mappings()
            .one_or_none()
        )
        if unit is None:
            raise P0CampaignNotFoundError("campaign unit is not registered")
        campaign = (
            connection.execute(
                text(
                    "SELECT LOWER(HEX(manifest_sha256)) manifest_sha256 FROM p0_campaign "
                    f"WHERE campaign_id=:campaign{lock}"
                ),
                {"campaign": campaign_id},
            )
            .mappings()
            .one()
        )
        self._require_manifest(str(campaign["manifest_sha256"]), manifest_sha256)
        return unit

    @staticmethod
    def _require_manifest(actual: str, expected: str) -> None:
        if actual != expected:
            raise P0CampaignConflictError("manifest digest mismatch")

    def _inspect(
        self, connection: Connection, campaign_id: str, *, current: bool = False
    ) -> P0CampaignEvidence | None:
        # Registration already owns all source/unit/campaign scope locks.
        # Its returned evidence must not come from a caller's older RR snapshot.
        lock = " FOR SHARE" if current else ""
        campaign = (
            connection.execute(
                text(
                    "SELECT campaign_id,LOWER(HEX(manifest_sha256)) manifest_sha256 "
                    f"FROM p0_campaign WHERE campaign_id=:campaign{lock}"
                ),
                {"campaign": campaign_id},
            )
            .mappings()
            .one_or_none()
        )
        if campaign is None:
            return None
        rows = (
            connection.execute(
                text(
                    "SELECT u.*,a.status attempt_status,a.source_effect_state "
                    "FROM p0_campaign_unit u LEFT JOIN smartbi_extraction_attempt a "
                    "ON a.attempt_id=u.smartbi_attempt_id "
                    f"WHERE u.campaign_id=:campaign ORDER BY u.ordinal{lock}"
                ),
                {"campaign": campaign_id},
            )
            .mappings()
            .all()
        )
        return P0CampaignEvidence(
            str(campaign["campaign_id"]),
            str(campaign["manifest_sha256"]),
            tuple(_unit_evidence(row) for row in rows),
        )

    def _unit(
        self, connection: Connection, campaign_id: str, ordinal: int, *, current: bool = False
    ) -> P0UnitEvidence:
        lock = " FOR SHARE" if current else ""
        row = (
            connection.execute(
                text(
                    "SELECT u.*,a.status attempt_status,a.source_effect_state "
                    "FROM p0_campaign_unit u LEFT JOIN smartbi_extraction_attempt a "
                    "ON a.attempt_id=u.smartbi_attempt_id "
                    f"WHERE u.campaign_id=:campaign AND u.ordinal=:ordinal{lock}"
                ),
                {"campaign": campaign_id, "ordinal": ordinal},
            )
            .mappings()
            .one()
        )
        return _unit_evidence(row)

    @staticmethod
    def _intent_for_campaign(
        connection: Connection,
        campaign_id: str,
        ordinal: int,
        *,
        current: bool = False,
    ) -> P0ExecutionIntent | None:
        lock = " FOR SHARE" if current else ""
        row = (
            connection.execute(
                text(
                    "SELECT LOWER(HEX(intent_token)) intent_token,campaign_id,ordinal,"
                    "LOWER(HEX(manifest_sha256)) manifest_sha256,source_resource_id,"
                    "LOWER(HEX(approval_token)) approval_token,"
                    "LOWER(HEX(readiness_sha256)) readiness_sha256,"
                    "source_alias,institution_id,business_date,source_start_date,"
                    "source_end_date,source_limit,"
                    "LOWER(HEX(cli_artifact_sha256)) cli_artifact_sha256,"
                    "cli_version," + BINDING_SELECT + "created_at_utc "
                    "FROM p0_execution_intent WHERE campaign_id=:campaign "
                    f"AND ordinal=:ordinal{lock}"
                ),
                {"campaign": campaign_id, "ordinal": ordinal},
            )
            .mappings()
            .one_or_none()
        )
        return _intent(row) if row is not None else None

    @staticmethod
    def _find_continuation(
        connection: Connection, decision: P0ContinuationDecision
    ) -> P0ContinuationDecision | None:
        result = connection.execute(
            text("CALL inspect_p0_continuation_decision(:campaign,:manifest,:token)"),
            {
                "campaign": decision.campaign_id,
                "manifest": decision.manifest_sha256,
                "token": decision.continuation_token,
            },
        )
        row = result.mappings().one_or_none()
        result.close()
        return _continuation(row) if row is not None else None

    def _inspect_continuation_external(
        self, decision: P0ContinuationDecision
    ) -> P0ContinuationDecision | None:
        try:
            with self._engine.connect() as connection:
                return self._find_continuation(connection, decision)
        except DBAPIError:
            return None

    def _mutate(self, operation: Callable[[], _T], recover: Callable[[], _T | None]) -> _T:
        for attempt in range(self._max_attempts):
            try:
                return operation()
            except (
                P0CampaignConflictError,
                P0CampaignIntegrityError,
                P0CampaignNotFoundError,
                P0CampaignStoppedError,
            ):
                raise
            except DBAPIError as error:
                decision = classify_mysql_error(error)
                if decision.code is PersistenceErrorCode.CONNECTION_LOST:
                    recovered = recover()
                    if recovered is not None:
                        return recovered
                elif decision.code not in {
                    PersistenceErrorCode.DEADLOCK,
                    PersistenceErrorCode.LOCK_TIMEOUT,
                }:
                    raise P0CampaignIntegrityError(
                        f"campaign persistence failed: {decision.code.value}"
                    ) from None
                if attempt + 1 >= self._max_attempts:
                    raise P0CampaignIntegrityError(
                        f"campaign persistence failed: {decision.code.value}"
                    ) from None
                self._sleeper(min(self._retry_backoff_seconds * (attempt + 1), 60.0))
        raise P0CampaignIntegrityError("campaign persistence attempts exhausted")

    def _new_token(self) -> str:
        token = self._token_factory()
        _require_digest("generated token", token)
        return token


def _unit_evidence(row: RowMapping) -> P0UnitEvidence:
    input_id = _hex_or_none(row["input_version_id"])
    package_id = _int_or_none(row["smartbi_package_id"])
    attempt_id = _int_or_none(row["smartbi_attempt_id"])
    effect = row["source_effect_state"]
    status = row["attempt_status"]
    if input_id is not None:
        state = P0EvidenceState.INPUT_COMMITTED
    elif package_id is not None:
        state = P0EvidenceState.RAW_COMPLETE
    elif effect in {"active", "unknown", "launched"}:
        state = P0EvidenceState.UNRESOLVED
    elif status == "failed":
        state = P0EvidenceState.FAILED
    elif attempt_id is not None:
        state = P0EvidenceState.SOURCE_ATTEMPTED
    else:
        state = P0EvidenceState.NOT_ATTEMPTED
    return P0UnitEvidence(
        ordinal=int(row["ordinal"]),
        source_resource_id=str(row["source_resource_id"]),
        source_alias=str(row["source_alias"]),
        institution_id=str(row["institution_id"]),
        institution_name=str(row["institution_name"]),
        business_date=cast(date, row["business_date"]),
        control_state=str(row["control_state"]),
        formal_launch_consumed=bool(row["formal_launch_consumed"]),
        smartbi_unit_id=_int_or_none(row["smartbi_unit_id"]),
        smartbi_attempt_id=attempt_id,
        smartbi_package_id=package_id,
        intent_token=_hex_or_none(row["intent_token"]),
        cli_row_count=_int_or_none(row["cli_row_count"]),
        cli_total_rows=_int_or_none(row["cli_total_rows"]),
        parsed_row_count=_int_or_none(row["parsed_row_count"]),
        manifest_raw_row_count=_int_or_none(row["manifest_raw_row_count"]),
        input_version_id=input_id,
        state=state,
    )


def _intent(row: RowMapping) -> P0ExecutionIntent:
    return P0ExecutionIntent(
        intent_token=str(row["intent_token"]),
        campaign_id=str(row["campaign_id"]),
        ordinal=int(row["ordinal"]),
        manifest_sha256=str(row["manifest_sha256"]),
        approval_token=str(row["approval_token"]),
        readiness_sha256=str(row["readiness_sha256"]),
        source_resource_id=str(row["source_resource_id"]),
        source_alias=str(row["source_alias"]),
        institution_id=str(row["institution_id"]),
        business_date=cast(date, row["business_date"]),
        source_start_date=cast(date, row["source_start_date"]),
        source_end_date=cast(date, row["source_end_date"]),
        source_limit=_int_or_none(row["source_limit"]),
        cli_artifact_sha256=str(row["cli_artifact_sha256"]),
        cli_version=str(row["cli_version"]),
        created_at_utc=_utc_aware(cast(datetime, row["created_at_utc"])),
        managed_binding=binding_from_row(cast(Mapping[str, object], row)),
    )


def _continuation(row: RowMapping) -> P0ContinuationDecision:
    return P0ContinuationDecision(
        continuation_token=str(row["continuation_token"]),
        campaign_id=str(row["campaign_id"]),
        manifest_sha256=str(row["manifest_sha256"]),
        affected_ordinal=int(row["affected_ordinal"]),
        target_ordinal=int(row["target_ordinal"]),
        actor=str(row["actor"]),
        classified_cause=str(row["classified_cause"]),
        evidence_sha256=str(row["evidence_sha256"]),
        scope_assessment=str(row["scope_assessment"]),
        renewed_readiness_sha256=str(row["readiness_sha256"]),
        approval_token=str(row["approval_token"]),
        created_at_utc=_utc_aware(cast(datetime, row["created_at_utc"])),
    )


def _validate_attachment_inputs(
    campaign_id: str,
    ordinal: int,
    manifest_sha256: str,
    intent_token: str,
    smartbi_unit_id: int,
    smartbi_attempt_id: int | None,
    smartbi_package_id: int | None,
    cli_artifact_sha256: str,
    cli_version: str,
    cli_row_count: int | None,
    cli_total_rows: int | None,
    parsed_row_count: int | None,
    manifest_raw_row_count: int | None,
) -> None:
    _require_text("campaign_id", campaign_id)
    _require_ordinal(ordinal)
    _require_digest("expected_manifest_sha256", manifest_sha256)
    _require_digest("intent_token", intent_token)
    _require_digest("cli_artifact_sha256", cli_artifact_sha256)
    _require_text("cli_version", cli_version)
    for name, value, nullable in (
        ("smartbi_unit_id", smartbi_unit_id, False),
        ("smartbi_attempt_id", smartbi_attempt_id, True),
        ("smartbi_package_id", smartbi_package_id, True),
    ):
        if value is None and nullable:
            continue
        if type(value) is not int or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if smartbi_package_id is not None and smartbi_attempt_id is None:
        raise ValueError("package evidence requires attempt evidence")
    for name, value in (
        ("cli_row_count", cli_row_count),
        ("cli_total_rows", cli_total_rows),
        ("parsed_row_count", parsed_row_count),
        ("manifest_raw_row_count", manifest_raw_row_count),
    ):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{name} must be a nonnegative integer or None")


def _require_ordinal(value: int) -> None:
    if type(value) is not int or not 1 <= value <= 14:
        raise ValueError("ordinal must be an integer between 1 and 14")


def _require_text(name: str, value: str) -> None:
    if type(value) is not str or not value or any(ord(char) < 32 for char in value):
        raise ValueError(f"{name} must be a non-empty exact string")


def _require_digest(name: str, value: str) -> None:
    if (
        type(value) is not str
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValueError(f"{name} must be lowercase SHA-256")


def _utc_naive(value: datetime) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be an aware datetime")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _utc_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _hex_or_none(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value).hex()
    raise P0CampaignIntegrityError("binary identity is invalid")


def _int_or_none(value: object) -> int | None:
    return None if value is None else int(cast(int, value))


__all__ = [
    "P0CampaignConflictError",
    "P0CampaignError",
    "P0CampaignEvidence",
    "P0CampaignIntegrityError",
    "P0CampaignNotFoundError",
    "P0CampaignRepository",
    "P0CampaignStoppedError",
    "P0ContinuationDecision",
    "P0EvidenceState",
    "P0ExecutionIntent",
    "P0UnitEvidence",
]
