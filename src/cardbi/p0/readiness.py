"""Zero-source-effect P0 readiness evaluation over read-only evidence."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
import hashlib
import json
from pathlib import PureWindowsPath
import ssl
from typing import Protocol, cast

from sqlalchemy import Engine, event
from sqlalchemy.exc import DBAPIError

from cardbi.config.database import DatabaseSettings, TlsMode
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.p0.attestation import ManagedNodeAttestation, ManagedNodeAttestationV2
from cardbi.p0.binding import P0CapabilityBinding, binding_from_row
from cardbi.p0.contract import P0CampaignManifest
from cardbi.p0.readiness_inventory import READINESS_BODY_SHA256


class P0ReadinessFindingCode(StrEnum):
    """Safe bounded findings; no supplied values are rendered."""

    CAMPAIGN_SCOPE = "campaign_scope"
    EXISTING_EFFECT = "existing_effect"
    RETRY_POLICY = "retry_policy"
    CLI_IDENTITY = "cli_identity"
    CAPABILITY_BINDING = "capability_binding"
    CLI_EXPIRED = "cli_expired"
    CREDENTIAL_EXPIRED = "credential_expired"
    MANAGED_ROOTS = "managed_roots"
    ATTESTATION_FRESHNESS = "attestation_freshness"
    DATABASE_IDENTITY = "database_identity"
    DATABASE_TLS = "database_tls"
    SCHEMA = "schema"
    GRANTS = "grants"
    DISK = "disk"
    APPROVAL_MISSING = "approval_missing"
    APPROVAL_MISMATCH = "approval_mismatch"
    PROBE_UNAVAILABLE = "probe_unavailable"


class P0ReadinessProbeError(RuntimeError):
    """A read-only probe failed; supplied details must not cross the boundary."""


@dataclass(frozen=True, slots=True)
class P0ReadinessApproval:
    """Latest immutable operator approval returned by the read-only probe."""

    approval_token: str
    campaign_id: str
    manifest_sha256: str
    attestation_sha256: str
    readiness_sha256: str
    created_at_utc: datetime
    managed_binding: P0CapabilityBinding | None = None
    cli_artifact_sha256: str | None = None
    cli_version: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "approval_token",
            "manifest_sha256",
            "attestation_sha256",
            "readiness_sha256",
        ):
            _require_digest(name, getattr(self, name))
        _require_text("campaign_id", self.campaign_id)
        _require_utc("created_at_utc", self.created_at_utc)


@dataclass(frozen=True, slots=True)
class P0ReadinessCensus:
    """Pre-existing authoritative counts, kept separate from this check's effects."""

    source_units: int
    source_attempts: int
    contained_child_launches: int
    packages: int
    input_versions: int
    execution_intents: int

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError("readiness census counts must be nonnegative integers")


@dataclass(frozen=True, slots=True)
class P0ReadinessSnapshot:
    """One consistent read-only database/host projection from an approved probe."""

    campaign_id: str
    manifest_sha256: str
    unit_count: int
    formal_launch_consumed_count: int
    halted_count: int
    complete_count: int
    database_current_user: str
    database_name: str
    tls_identity: str
    schema_revision: str
    schema_fingerprint_sha256: str
    grants_fingerprint_sha256: str
    schema_exact: bool
    grants_exact: bool
    available_disk_bytes: int
    census: P0ReadinessCensus
    latest_approval: P0ReadinessApproval | None
    renewed_evidence_exact: bool = False
    authorized_ordinal: int | None = None
    recoverable_intent_count: int = 0
    database_endpoint_sha256: str = "0" * 64
    managed_binding: P0CapabilityBinding | None = None

    def __post_init__(self) -> None:
        for name in (
            "campaign_id",
            "database_current_user",
            "database_name",
            "tls_identity",
            "schema_revision",
        ):
            _require_text(name, getattr(self, name))
        for name in (
            "manifest_sha256",
            "schema_fingerprint_sha256",
            "grants_fingerprint_sha256",
            "database_endpoint_sha256",
        ):
            _require_digest(name, getattr(self, name))
        for name in (
            "unit_count",
            "formal_launch_consumed_count",
            "halted_count",
            "complete_count",
            "available_disk_bytes",
            "recoverable_intent_count",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError("readiness snapshot counts must be nonnegative integers")
        if self.recoverable_intent_count > 1:
            raise ValueError("at most one current intent is recoverable")
        if self.authorized_ordinal is not None and (
            type(self.authorized_ordinal) is not int or not 1 <= self.authorized_ordinal <= 14
        ):
            raise ValueError("authorized ordinal must be in the frozen scope")
        if (
            type(self.renewed_evidence_exact) is not bool
            or type(self.schema_exact) is not bool
            or type(self.grants_exact) is not bool
        ):
            raise TypeError("readiness exactness flags must be booleans")
        if type(self.census) is not P0ReadinessCensus:
            raise TypeError("census must be an exact P0ReadinessCensus")
        if (
            self.latest_approval is not None
            and type(self.latest_approval) is not P0ReadinessApproval
        ):
            raise TypeError("latest_approval must be an exact P0ReadinessApproval or None")


@dataclass(frozen=True, slots=True)
class P0ReadinessReport:
    """Safe readiness decision; it contains no path, account, DSN, or secret."""

    ready: bool
    readiness_sha256: str
    attestation_sha256: str
    finding_codes: tuple[P0ReadinessFindingCode, ...]
    unit_count: int
    census: P0ReadinessCensus
    approval_token: str | None = None
    managed_binding: P0CapabilityBinding | None = None
    attestation_version: int | None = None


class P0ReadinessProbe(Protocol):
    """Read-only projection boundary; implementations must perform no repair."""

    def inspect_readiness(self, manifest: P0CampaignManifest) -> P0ReadinessSnapshot: ...


class MySqlP0ReadinessProbe:
    """Project one fail-closed readiness snapshot without repairing evidence."""

    __slots__ = (
        "_available_disk_bytes",
        "_engine",
        "_expected_grants",
        "_tls_identity",
        "_tls_identity_verified",
        "_managed_binding",
    )

    _FIELDS = frozenset(
        {
            "campaign_id",
            "manifest_sha256",
            "frozen_unit_count",
            "unit_count",
            "formal_launch_consumed_count",
            "halted_count",
            "complete_count",
            "source_unit_count",
            "source_attempt_count",
            "source_launch_count",
            "package_count",
            "input_version_count",
            "intent_count",
            "approval_exists",
            "approval_token",
            "attestation_sha256",
            "readiness_sha256",
            "approval_created_at_utc",
            "schema_revision",
            "schema_exact",
            "schema_fingerprint_sha256",
            "renewed_evidence_exact",
            "authorized_ordinal",
            "recoverable_intent_count",
            "approval_attestation_version",
            "approval_cli_artifact_sha256",
            "approval_cli_version",
            *("approval_" + name for name in P0CapabilityBinding.__dataclass_fields__),
        }
    )

    def __init__(
        self,
        *,
        engine: Engine,
        expected_grants: tuple[str, ...],
        tls_identity: str,
        available_disk_bytes: Callable[[], int],
        managed_binding: Callable[[], P0CapabilityBinding] | None = None,
    ) -> None:
        if not isinstance(engine, Engine):
            raise TypeError("engine must be a SQLAlchemy Engine")
        if type(expected_grants) is not tuple:
            raise TypeError("expected_grants must be an exact tuple")
        self._expected_grants = _normalize_grants(expected_grants)
        _require_text("tls_identity", tls_identity)
        if not callable(available_disk_bytes):
            raise TypeError("available_disk_bytes must be callable")
        self._engine = engine
        self._tls_identity = engine.url.host or "tls.unavailable"
        self._tls_identity_verified = (
            _engine_verifies_tls_identity(engine)
            and self._tls_identity.casefold() == tls_identity.casefold()
        )
        self._available_disk_bytes = available_disk_bytes
        self._managed_binding = managed_binding

        def record_transport(
            _dialect: object, record: object, _args: object, params: dict[str, object]
        ) -> None:
            # Capture effective connect_args, after SQLAlchemy URL adaptation.
            # Store no credentials. A live TLS cipher alone is insufficient.
            ssl_options = params.get("ssl")
            nested = ssl_options if isinstance(ssl_options, dict) else {}
            # PyMySQL replaces the entire nested mapping when any scalar SSL
            # option activates its override branch, including the CA setting.
            scalar_override = any(
                params.get(name)
                for name in (
                    "ssl_ca",
                    "ssl_cert",
                    "ssl_key",
                    "ssl_verify_cert",
                    "ssl_verify_identity",
                )
            )
            ca = params.get("ssl_ca") if scalar_override else nested.get("ca")
            configured = (
                not params.get("ssl_disabled")
                and params.get("ssl_verify_cert") is not False
                and params.get("ssl_verify_identity") is not False
            )
            info = getattr(record, "info")
            info["p0_tls_endpoint"] = (
                params.get("host"),
                params.get("port", 3306),
                params.get("database", params.get("db")),
                ca,
                configured,
            )

        event.listen(engine, "do_connect", record_transport)

    def inspect_readiness(self, manifest: P0CampaignManifest) -> P0ReadinessSnapshot:
        """Read one repeatable-read snapshot; never create, repair, or attach evidence."""
        if type(manifest) is not P0CampaignManifest:
            raise TypeError("manifest must be an exact P0CampaignManifest")
        manifest.verify_integrity()
        available_disk_bytes = self._read_available_disk_bytes()
        try:
            with self._engine.connect().execution_options(
                isolation_level="REPEATABLE READ"
            ) as connection:
                connection.exec_driver_sql("START TRANSACTION READ ONLY")
                current_user, database_name = connection.exec_driver_sql(
                    "SELECT CURRENT_USER(),DATABASE()"
                ).one()
                ssl_status = connection.exec_driver_sql(
                    "SHOW SESSION STATUS LIKE 'Ssl_cipher'"
                ).one()
                transport = connection.info.get("p0_tls_endpoint")
                endpoint = "0" * 64
                transport_verified = False
                if isinstance(transport, tuple) and len(transport) == 5:
                    host, port, database, ca, verify = transport
                    driver = connection.connection.driver_connection
                    context = getattr(driver, "ctx", None)
                    socket = getattr(driver, "_sock", None)
                    driver_database = getattr(driver, "db", None)
                    if isinstance(driver_database, bytes):
                        driver_database = driver_database.decode("utf-8")
                    transport_verified = (
                        verify is True
                        and bool(ca)
                        and host == self._engine.url.host
                        and port == self._engine.url.port
                        and database == self._engine.url.database
                        and _path_key(ca) == _path_key(self._engine.url.query.get("ssl_ca"))
                        and getattr(driver, "host", None) == host
                        and getattr(driver, "port", None) == port
                        and driver_database == database
                        and isinstance(context, ssl.SSLContext)
                        and context.verify_mode == ssl.CERT_REQUIRED
                        and context.check_hostname is True
                        and getattr(socket, "context", None) is context
                        and getattr(socket, "server_hostname", None) == host
                    )
                    if transport_verified:
                        endpoint = _endpoint_digest(str(host), int(port), str(database), str(ca))
                tls_identity = (
                    self._tls_identity
                    if ssl_status[1] and self._tls_identity_verified and transport_verified
                    else "tls.unavailable"
                )
                actual_grants = _normalize_grants(
                    tuple(
                        str(row[0])
                        for row in connection.exec_driver_sql(
                            "SHOW GRANTS FOR CURRENT_USER()"
                        ).all()
                    )
                )
                definition_result = connection.exec_driver_sql(
                    "CALL inspect_p0_readiness_definition()"
                )
                try:
                    definitions = definition_result.mappings().all()
                finally:
                    definition_result.close()
                if len(definitions) != 1 or set(definitions[0]) != {
                    "readiness_body_sha256",
                    "definition_metadata_exact",
                }:
                    raise ValueError("readiness definition contract mismatch")
                definition = definitions[0]
                body_digest = _optional_digest(definition["readiness_body_sha256"])
                definition_exact = (
                    _binary_flag(
                        "definition_metadata_exact", definition["definition_metadata_exact"]
                    )
                    and body_digest == READINESS_BODY_SHA256
                )
                result = connection.exec_driver_sql(
                    "CALL inspect_p0_readiness(%s,%s)",
                    (manifest.campaign_id, manifest.manifest_sha256),
                )
                try:
                    rows = result.mappings().all()
                finally:
                    result.close()
                if len(rows) != 1 or frozenset(rows[0]) != self._FIELDS:
                    raise ValueError("readiness projection contract mismatch")
                snapshot = self._snapshot_from_row(
                    dict(rows[0]),
                    current_user=current_user,
                    database_name=database_name,
                    tls_identity=tls_identity,
                    actual_grants=actual_grants,
                    available_disk_bytes=available_disk_bytes,
                )
                snapshot = replace(
                    snapshot,
                    managed_binding=self._managed_binding() if self._managed_binding else None,
                    database_endpoint_sha256=endpoint,
                    schema_exact=snapshot.schema_exact and definition_exact,
                    schema_fingerprint_sha256=_canonical_string_tuple_sha256(
                        (
                            "cardbi.p0.readiness-attestation.v2",
                            snapshot.schema_fingerprint_sha256,
                            body_digest,
                            "exact" if definition_exact else "unverified",
                        )
                    ),
                )
                connection.rollback()
                return snapshot
        except DBAPIError:
            raise P0ReadinessProbeError("P0 readiness probe failed") from None
        except KeyError, TypeError, ValueError:
            raise P0ReadinessProbeError("P0 readiness probe returned invalid evidence") from None

    def _read_available_disk_bytes(self) -> int:
        try:
            value = self._available_disk_bytes()
            if type(value) is not int or value < 0:
                raise ValueError("disk evidence must be a nonnegative integer")
            return value
        except Exception:
            raise P0ReadinessProbeError("P0 disk evidence probe failed") from None

    def _snapshot_from_row(
        self,
        row: dict[str, object],
        *,
        current_user: object,
        database_name: object,
        tls_identity: str,
        actual_grants: tuple[str, ...],
        available_disk_bytes: int,
    ) -> P0ReadinessSnapshot:
        campaign_id = _optional_text(row["campaign_id"], missing="campaign.missing")
        manifest_sha256 = _optional_digest(row["manifest_sha256"])
        approval_exists = _binary_flag("approval_exists", row["approval_exists"])
        latest_approval: P0ReadinessApproval | None = None
        if approval_exists:
            latest_approval = P0ReadinessApproval(
                approval_token=_exact_digest("approval_token", row["approval_token"]),
                campaign_id=campaign_id,
                manifest_sha256=manifest_sha256,
                attestation_sha256=_exact_digest("attestation_sha256", row["attestation_sha256"]),
                readiness_sha256=_exact_digest("readiness_sha256", row["readiness_sha256"]),
                created_at_utc=_database_utc(row["approval_created_at_utc"]),
                managed_binding=binding_from_row(
                    {
                        name: row.get("approval_" + name)
                        for name in (
                            "attestation_version",
                            *P0CapabilityBinding.__dataclass_fields__,
                        )
                    }
                ),
                cli_artifact_sha256=cast(str | None, row["approval_cli_artifact_sha256"]),
                cli_version=cast(str | None, row["approval_cli_version"]),
            )
        elif any(
            row[name] is not None
            for name in (
                "approval_token",
                "attestation_sha256",
                "readiness_sha256",
                "approval_created_at_utc",
                "approval_attestation_version",
                "approval_cli_artifact_sha256",
                "approval_cli_version",
                *("approval_" + name for name in P0CapabilityBinding.__dataclass_fields__),
            )
        ):
            raise ValueError("absent approval must have a null evidence tuple")

        _exact_count("frozen_unit_count", row["frozen_unit_count"])
        grants_fingerprint = _canonical_string_tuple_sha256(actual_grants)
        return P0ReadinessSnapshot(
            campaign_id=campaign_id,
            manifest_sha256=manifest_sha256,
            unit_count=_exact_count("unit_count", row["unit_count"]),
            formal_launch_consumed_count=_exact_count(
                "formal_launch_consumed_count", row["formal_launch_consumed_count"]
            ),
            halted_count=_exact_count("halted_count", row["halted_count"]),
            complete_count=_exact_count("complete_count", row["complete_count"]),
            database_current_user=_exact_text("database_current_user", current_user),
            database_name=_exact_text("database_name", database_name),
            tls_identity=tls_identity,
            schema_revision=_exact_text("schema_revision", row["schema_revision"]),
            schema_fingerprint_sha256=_exact_digest(
                "schema_fingerprint_sha256", row["schema_fingerprint_sha256"]
            ),
            grants_fingerprint_sha256=grants_fingerprint,
            schema_exact=_binary_flag("schema_exact", row["schema_exact"]),
            grants_exact=actual_grants == self._expected_grants,
            available_disk_bytes=available_disk_bytes,
            census=P0ReadinessCensus(
                source_units=_exact_count("source_unit_count", row["source_unit_count"]),
                source_attempts=_exact_count("source_attempt_count", row["source_attempt_count"]),
                contained_child_launches=_exact_count(
                    "source_launch_count", row["source_launch_count"]
                ),
                packages=_exact_count("package_count", row["package_count"]),
                input_versions=_exact_count("input_version_count", row["input_version_count"]),
                execution_intents=_exact_count("intent_count", row["intent_count"]),
            ),
            latest_approval=latest_approval,
            renewed_evidence_exact=_binary_flag(
                "renewed_evidence_exact", row["renewed_evidence_exact"]
            ),
            authorized_ordinal=_exact_count("authorized_ordinal", row["authorized_ordinal"])
            if row["authorized_ordinal"] is not None
            else None,
            recoverable_intent_count=_exact_count(
                "recoverable_intent_count", row["recoverable_intent_count"]
            ),
        )


class P0ReadinessService:
    """Evaluate approved managed-node evidence without reaching the source."""

    def __init__(
        self,
        *,
        probe: P0ReadinessProbe,
        settings: SmartBiSettings,
        database_settings: DatabaseSettings,
        attestation: ManagedNodeAttestation,
        source_attempt_limit: int,
        minimum_available_disk_bytes: int,
        maximum_attestation_age: timedelta,
        clock: Callable[[], datetime],
    ) -> None:
        if type(settings) is not SmartBiSettings:
            raise TypeError("settings must be an exact SmartBiSettings")
        if type(database_settings) is not DatabaseSettings:
            raise TypeError("database_settings must be an exact DatabaseSettings")
        if type(attestation) not in (ManagedNodeAttestation, ManagedNodeAttestationV2):
            raise TypeError("attestation must be an exact ManagedNodeAttestation")
        if type(source_attempt_limit) is not int or source_attempt_limit <= 0:
            raise ValueError("source_attempt_limit must be positive")
        if type(minimum_available_disk_bytes) is not int or minimum_available_disk_bytes <= 0:
            raise ValueError("minimum_available_disk_bytes must be positive")
        if type(maximum_attestation_age) is not timedelta or maximum_attestation_age <= timedelta(
            0
        ):
            raise ValueError("maximum_attestation_age must be positive")
        attestation.verify_integrity()
        self._probe = probe
        self._settings = settings
        self._database = database_settings
        self._attestation = attestation
        self._source_attempt_limit = source_attempt_limit
        self._minimum_disk = minimum_available_disk_bytes
        self._maximum_attestation_age = maximum_attestation_age
        self._clock = clock

    def check(self, manifest: P0CampaignManifest, *, renewed: bool = False) -> P0ReadinessReport:
        """Return a deterministic report using only read-only probe evidence."""
        if type(manifest) is not P0CampaignManifest:
            raise TypeError("manifest must be an exact P0CampaignManifest")
        manifest.verify_integrity()
        self._attestation.verify_integrity()
        now = self._clock()
        _require_utc("clock", now)
        try:
            snapshot = self._probe.inspect_readiness(manifest)
        except P0ReadinessProbeError:
            return P0ReadinessReport(
                ready=False,
                readiness_sha256="0" * 64,
                attestation_sha256=self._attestation.attestation_sha256,
                finding_codes=(P0ReadinessFindingCode.PROBE_UNAVAILABLE,),
                unit_count=0,
                census=P0ReadinessCensus(0, 0, 0, 0, 0, 0),
            )
        if type(snapshot) is not P0ReadinessSnapshot:
            raise TypeError("probe must return an exact P0ReadinessSnapshot")
        readiness_sha256 = _readiness_digest(
            manifest,
            self._settings,
            self._database,
            self._attestation,
            snapshot,
            self._source_attempt_limit,
        )
        findings: list[P0ReadinessFindingCode] = []

        binding = (
            self._attestation.binding
            if type(self._attestation) is ManagedNodeAttestationV2
            else None
        )
        if (
            binding is None
            or snapshot.managed_binding != binding
            or binding.capability_profile_sha256 != self._settings.capability_profile_sha256
            or self._settings.profile_mode.value != "managed-service"
        ):
            findings.append(P0ReadinessFindingCode.CAPABILITY_BINDING)

        if (
            snapshot.campaign_id != manifest.campaign_id
            or snapshot.manifest_sha256 != manifest.manifest_sha256
            or snapshot.unit_count != 14
            or snapshot.census.source_units != 14
        ):
            findings.append(P0ReadinessFindingCode.CAMPAIGN_SCOPE)
        existing_effect = (
            snapshot.formal_launch_consumed_count != 0
            or snapshot.halted_count != 0
            or snapshot.complete_count != 0
            or any(
                value != 0
                for value in (
                    snapshot.census.source_attempts,
                    snapshot.census.contained_child_launches,
                    snapshot.census.packages,
                    snapshot.census.input_versions,
                    snapshot.census.execution_intents,
                )
            )
        )
        if existing_effect and not (
            renewed and (snapshot.renewed_evidence_exact or _prelaunch_only(snapshot))
        ):
            findings.append(P0ReadinessFindingCode.EXISTING_EFFECT)
        if self._settings.max_attempts != 1 or self._source_attempt_limit != 1:
            findings.append(P0ReadinessFindingCode.RETRY_POLICY)
        if (
            self._settings.node_id != self._attestation.node_identity
            or self._settings.executable_sha256 != self._attestation.cli_artifact_sha256
            or self._settings.approved_tool_version != self._attestation.cli_version
            or self._settings.tool_expires_at != self._attestation.cli_expires_at_utc
        ):
            findings.append(P0ReadinessFindingCode.CLI_IDENTITY)
        if self._settings.tool_expires_at <= now or self._attestation.cli_expires_at_utc <= now:
            findings.append(P0ReadinessFindingCode.CLI_EXPIRED)
        if self._settings.credential_expires_at <= now:
            findings.append(P0ReadinessFindingCode.CREDENTIAL_EXPIRED)
        if tuple(
            _path_key(path)
            for path in (
                self._settings.raw_root,
                self._settings.staging_root,
                self._settings.temp_root,
            )
        ) != tuple(
            _path_key(path)
            for path in (
                self._attestation.raw_root,
                self._attestation.staging_root,
                self._attestation.temp_root,
            )
        ):
            findings.append(P0ReadinessFindingCode.MANAGED_ROOTS)
        if (
            self._attestation.observed_at_utc > now
            or now - self._attestation.observed_at_utc > self._maximum_attestation_age
        ):
            findings.append(P0ReadinessFindingCode.ATTESTATION_FRESHNESS)
        if (
            self._database.profile != "production"
            or self._database.database != "cardbi_dev"
            or self._database.username != "cardbi_operator"
            or snapshot.database_name != self._database.database
            or snapshot.database_current_user != "cardbi_operator@%"
            or self._attestation.database_current_user != "cardbi_collector@%"
        ):
            findings.append(P0ReadinessFindingCode.DATABASE_IDENTITY)
        if (
            self._database.tls_mode is not TlsMode.VERIFY_IDENTITY
            or self._database.tls_ca_path is None
            or snapshot.tls_identity != self._attestation.tls_identity
            or snapshot.tls_identity.casefold() != self._database.host.casefold()
            or snapshot.database_endpoint_sha256
            != _endpoint_digest(
                self._database.host,
                self._database.port,
                self._database.database,
                str(self._database.tls_ca_path),
            )
        ):
            findings.append(P0ReadinessFindingCode.DATABASE_TLS)
        if snapshot.schema_revision != "20261013_10" or not snapshot.schema_exact:
            findings.append(P0ReadinessFindingCode.SCHEMA)
        if not snapshot.grants_exact:
            findings.append(P0ReadinessFindingCode.GRANTS)
        if snapshot.available_disk_bytes < self._minimum_disk:
            findings.append(P0ReadinessFindingCode.DISK)

        approval = snapshot.latest_approval
        if approval is None:
            findings.append(P0ReadinessFindingCode.APPROVAL_MISSING)
        elif (
            approval.campaign_id != manifest.campaign_id
            or approval.manifest_sha256 != manifest.manifest_sha256
            or approval.attestation_sha256 != self._attestation.attestation_sha256
            or approval.readiness_sha256 != readiness_sha256
            or approval.managed_binding != binding
            or approval.cli_artifact_sha256 != self._settings.executable_sha256
            or approval.cli_version != self._settings.approved_tool_version
            or approval.created_at_utc < self._attestation.observed_at_utc
            or approval.created_at_utc > now
        ):
            findings.append(P0ReadinessFindingCode.APPROVAL_MISMATCH)

        finding_codes = tuple(dict.fromkeys(findings))
        return P0ReadinessReport(
            ready=not finding_codes,
            readiness_sha256=readiness_sha256,
            attestation_sha256=self._attestation.attestation_sha256,
            finding_codes=finding_codes,
            unit_count=snapshot.unit_count,
            census=snapshot.census,
            approval_token=approval.approval_token if approval is not None else None,
            managed_binding=binding,
            attestation_version=2 if binding is not None else None,
        )


def _readiness_digest(
    manifest: P0CampaignManifest,
    settings: SmartBiSettings,
    database: DatabaseSettings,
    attestation: ManagedNodeAttestation,
    snapshot: P0ReadinessSnapshot,
    source_attempt_limit: int,
) -> str:
    body = {
        "contract_version": 2,
        "managed_binding": attestation.binding.mapping()
        if type(attestation) is ManagedNodeAttestationV2
        else None,
        "campaign_id": manifest.campaign_id,
        "manifest_sha256": manifest.manifest_sha256,
        "attestation_sha256": attestation.attestation_sha256,
        "node_identity": settings.node_id,
        "cli_artifact_sha256": settings.executable_sha256,
        "cli_version": settings.approved_tool_version,
        "cli_expires_at_utc": _format_utc(settings.tool_expires_at),
        "credential_expires_at_utc": _format_utc(settings.credential_expires_at),
        "raw_root": _path_key(settings.raw_root),
        "staging_root": _path_key(settings.staging_root),
        "temp_root": _path_key(settings.temp_root),
        "database_profile": database.profile,
        "database_name": database.database,
        "database_username": database.username,
        "database_tls_mode": database.tls_mode.value,
        "database_endpoint_sha256": snapshot.database_endpoint_sha256,
        "schema_revision": snapshot.schema_revision,
        "schema_fingerprint_sha256": snapshot.schema_fingerprint_sha256,
        "grants_fingerprint_sha256": snapshot.grants_fingerprint_sha256,
        "source_attempt_limit": source_attempt_limit,
        "unit_count": snapshot.unit_count,
        "formal_launch_consumed_count": snapshot.formal_launch_consumed_count,
        "halted_count": snapshot.halted_count,
        "complete_count": snapshot.complete_count,
        "census": {
            "source_units": snapshot.census.source_units,
            "source_attempts": snapshot.census.source_attempts,
            "contained_child_launches": snapshot.census.contained_child_launches,
            "packages": snapshot.census.packages,
            "input_versions": snapshot.census.input_versions,
            "execution_intents": snapshot.census.execution_intents
            - (
                snapshot.census.execution_intents
                if _prelaunch_only(snapshot)
                else snapshot.recoverable_intent_count
            ),
        },
    }
    encoded = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _endpoint_digest(host: str, port: int, database: str, ca: str) -> str:
    body = (host.casefold(), port, database, _path_key(ca))
    return hashlib.sha256(json.dumps(body, separators=(",", ":")).encode("utf-8")).hexdigest()


def _prelaunch_only(snapshot: P0ReadinessSnapshot) -> bool:
    """Readiness renewal is preparatory; SQL rebind still proves locked zero effect."""
    return (
        snapshot.unit_count == snapshot.census.source_units == 14
        and snapshot.formal_launch_consumed_count
        == snapshot.halted_count
        == snapshot.complete_count
        == 0
        and snapshot.census.source_attempts == snapshot.census.contained_child_launches == 0
        and snapshot.census.packages == snapshot.census.input_versions == 0
        and snapshot.census.execution_intents <= 1
    )


def _path_key(value: object) -> str:
    return PureWindowsPath(str(value)).as_posix().casefold()


def _format_utc(value: datetime) -> str:
    _require_utc("timestamp", value)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalize_grants(values: tuple[str, ...]) -> tuple[str, ...]:
    normalized: list[str] = []
    for value in values:
        if type(value) is not str:
            raise TypeError("grants must contain exact strings")
        grant = " ".join(value.split())
        _require_text("grant", grant)
        normalized.append(grant)
    return tuple(sorted(normalized, key=lambda grant: grant.encode("utf-8")))


def _engine_verifies_tls_identity(engine: Engine) -> bool:
    query = engine.url.query
    return bool(query.get("ssl_ca")) and str(query.get("ssl_check_hostname", "")).casefold() in {
        "1",
        "true",
        "yes",
    }


def _canonical_string_tuple_sha256(values: tuple[str, ...]) -> str:
    encoded = json.dumps(
        values,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _exact_text(name: str, value: object) -> str:
    _require_text(name, value)
    return value  # type: ignore[return-value]


def _optional_text(value: object, *, missing: str) -> str:
    if value is None:
        return missing
    return _exact_text("optional text", value)


def _exact_digest(name: str, value: object) -> str:
    _require_digest(name, value)
    return value  # type: ignore[return-value]


def _optional_digest(value: object) -> str:
    if value is None:
        return "0" * 64
    return _exact_digest("optional digest", value)


def _exact_count(name: str, value: object) -> int:
    if type(value) is int and value >= 0:
        return value
    if type(value) is Decimal and value >= 0 and value == value.to_integral_value():
        return int(value)
    raise ValueError(f"{name} must be a nonnegative integer")


def _binary_flag(name: str, value: object) -> bool:
    if type(value) is not int or value not in {0, 1}:
        raise ValueError(f"{name} must be a binary integer")
    return bool(value)


def _database_utc(value: object) -> datetime:
    if type(value) is not datetime:
        raise ValueError("database timestamp must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    if value.utcoffset() != timedelta(0):
        raise ValueError("database timestamp must be UTC")
    return value.astimezone(timezone.utc)


def _require_text(name: str, value: object) -> None:
    if type(value) is not str or not value or any(ord(character) < 32 for character in value):
        raise ValueError(f"{name} must be nonempty safe text")


def _require_digest(name: str, value: object) -> None:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"{name} must be lowercase SHA-256")


def _require_utc(name: str, value: object) -> None:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must be UTC-aware")


__all__ = [
    "MySqlP0ReadinessProbe",
    "P0ReadinessApproval",
    "P0ReadinessCensus",
    "P0ReadinessFindingCode",
    "P0ReadinessProbe",
    "P0ReadinessProbeError",
    "P0ReadinessReport",
    "P0ReadinessService",
    "P0ReadinessSnapshot",
]
