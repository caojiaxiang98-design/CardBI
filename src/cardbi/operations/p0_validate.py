"""Closed operational CLI for the frozen P0 campaign.

Imports of source execution and credentials occur only after execute-next's
read-only operator readiness gate. Status/report use EXECUTE-only projections.
"""

import argparse
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from enum import IntEnum
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from typing import TYPE_CHECKING, Never, Protocol, cast

from cardbi.config.database import DatabaseRole, DatabaseSettings, TlsMode, create_mysql_engine
from cardbi.p0.contract import P0_MANIFEST_V1
from cardbi.p0.binding import P0CapabilityBinding, binding_from_row
from cardbi.p0.report import (
    CampaignState,
    InputState,
    P0CapabilityReport,
    P0Counts,
    P0UnitReport,
    RawState,
    SourceEffect,
    build_report,
    readiness_payload,
)
from cardbi.security.safe_path import is_windows_reparse_point

if TYPE_CHECKING:
    from sqlalchemy import Engine
    from cardbi.p0.readiness import P0ReadinessService


class ExitCode(IntEnum):
    SUCCESS = 0
    INVALID = 10
    NOT_READY = 20
    STOPPED = 30
    FAILED = 40
    UNRESOLVED = 50
    INTERNAL = 60


class _BoundaryError(Exception):
    def __init__(self, code: ExitCode) -> None:
        self.code = code
        super().__init__("p0.boundary")


class OperationsBackend(Protocol):
    role: DatabaseRole

    def readiness(self) -> dict[str, object]: ...
    def report(self) -> P0CapabilityReport: ...
    def execute_next(self) -> tuple[ExitCode, dict[str, object]]: ...
    def ingest(self, ordinal: int) -> tuple[ExitCode, dict[str, object]]: ...
    def close(self) -> None: ...


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("p0.invalid_arguments")


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    tokens = list(sys.argv[1:] if argv is None else argv)
    if len({x for x in tokens if x.startswith("--")}) != sum(x.startswith("--") for x in tokens):
        raise ValueError("p0.duplicate_argument")
    parser = _Parser(add_help=False, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    manifest = commands.add_parser("manifest", add_help=False, allow_abbrev=False)
    manifest.add_argument("--output", required=True)
    for command in ("readiness", "status", "report", "execute-next", "ingest"):
        child = commands.add_parser(command, add_help=False, allow_abbrev=False)
        child.add_argument("--campaign-id", required=True)
        child.add_argument("--manifest-sha256", required=True)
        if command == "report":
            child.add_argument("--output", required=True)
        if command == "ingest":
            child.add_argument("--ordinal", required=True, choices=[str(n) for n in range(1, 15)])
    result = parser.parse_args(tokens)
    if result.command != "manifest" and (
        result.campaign_id != P0_MANIFEST_V1.campaign_id
        or result.manifest_sha256 != P0_MANIFEST_V1.manifest_sha256
    ):
        raise ValueError("p0.campaign_mismatch")
    return result


def _personal_path(path: Path) -> bool:
    parts = {p.casefold() for p in path.parts}
    return bool(parts & {"users", "home", ".smartbiaic", ".env", ".idea"})


def _check_components(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts or _personal_path(path):
        raise ValueError("p0.unsafe_path")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            details = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(details.st_mode) or is_windows_reparse_point(details):
            raise ValueError("p0.unsafe_path")


def _evidence_root() -> Path:
    if os.environ.get("CARDBI_P0_MANAGED_NODE") != "approved":
        raise ValueError("p0.managed_node_required")
    root = Path(os.environ.get("CARDBI_P0_EVIDENCE_ROOT", ""))
    _check_components(root)
    if not root.is_dir() or root == Path(root.anchor):
        raise ValueError("p0.invalid_evidence_root")
    return root.resolve(strict=True)


def _output_path(value: str, command: str) -> Path:
    root = _evidence_root()
    candidate = Path(value)
    _check_components(candidate)
    allowed = {"manifest": {"manifest.json"}, "report": {"report.json", "report.md"}}[command]
    if candidate.name not in allowed or not candidate.parent.is_dir() or candidate.exists():
        raise ValueError("p0.invalid_output")
    parent = candidate.parent.resolve(strict=True)
    if not parent.is_relative_to(root):
        raise ValueError("p0.output_outside_evidence_root")
    # No filesystem/network/UNC/ADS aliases even on Windows.
    if str(candidate).startswith(("\\\\", "//")) or ":" in candidate.name:
        raise ValueError("p0.unsafe_output")
    return parent / candidate.name


def _write_output(path: Path, content: bytes) -> None:
    _check_components(path)
    # The managed root ACL must exclude untrusted writers; exclusive creation
    # protects immutable evidence. Never replace an existing report/manifest.
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _managed_document(key: str) -> bytes:
    root = _evidence_root()
    path = Path(os.environ.get(key, ""))
    _check_components(path)
    if not path.resolve(strict=True).is_relative_to(root) or not path.is_file():
        raise ValueError("p0.invalid_document")
    if path.stat().st_size > 65536:
        raise ValueError("p0.document_limit")
    return path.read_bytes()


def _positive_env(key: str, maximum: int) -> int:
    value = os.environ.get(key, "")
    if re.fullmatch(r"[1-9][0-9]*", value) is None or int(value) > maximum:
        raise ValueError("p0.invalid_limit")
    return int(value)


def _database(role: DatabaseRole) -> DatabaseSettings:
    settings = DatabaseSettings.from_env(role)
    if settings.profile != "production" or settings.tls_mode is not TlsMode.VERIFY_IDENTITY:
        raise _BoundaryError(ExitCode.NOT_READY)
    return settings


def _readiness_service() -> tuple[P0ReadinessService, Engine]:
    # Non-secret settings only. This function never imports source execution.
    from cardbi.connector.smartbi.settings import SmartBiSettings
    from cardbi.p0.attestation import ManagedNodeAttestation, ManagedNodeAttestationV2
    from cardbi.connector.smartbi.bindings import existing_profile, artifact_inspector
    from cardbi.p0.profile_evidence import observe_profile_binding
    from cardbi.p0.readiness import MySqlP0ReadinessProbe, P0ReadinessService

    attestation = ManagedNodeAttestation.from_json_bytes(
        _managed_document("CARDBI_P0_ATTESTATION_PATH")
    )
    if type(
        attestation
    ) is not ManagedNodeAttestationV2 or attestation.attestation_sha256 != os.environ.get(
        "CARDBI_P0_ATTESTATION_SHA256"
    ):
        raise _BoundaryError(ExitCode.NOT_READY)
    grants = json.loads(_managed_document("CARDBI_P0_OPERATOR_GRANTS_PATH"))
    if type(grants) is not list or not grants or any(type(x) is not str for x in grants):
        raise ValueError("p0.invalid_grants_document")
    settings = SmartBiSettings.from_env()
    profile = existing_profile(settings)
    inspector = artifact_inspector(settings)
    artifact = inspector.inspect()
    if (
        artifact.capability_profile_id != attestation.capability_profile_id
        or artifact.capability_profile_sha256 != attestation.capability_profile_sha256
        or artifact.executable_sha256 != attestation.cli_artifact_sha256
    ):
        raise _BoundaryError(ExitCode.NOT_READY)
    settings = replace(settings, approved_tool_version=artifact.reported_version)

    def observed_binding() -> P0CapabilityBinding:
        if inspector.inspect() != artifact:
            raise ValueError("p0.artifact_identity_changed")
        return observe_profile_binding(profile, attestation.binding)

    database = _database(DatabaseRole.OPERATOR)
    engine = create_mysql_engine(database)
    try:
        probe = MySqlP0ReadinessProbe(
            engine=engine,
            expected_grants=tuple(grants),
            tls_identity=attestation.tls_identity,
            available_disk_bytes=lambda: min(
                shutil.disk_usage(root).free
                for root in (settings.raw_root, settings.staging_root, settings.temp_root)
            ),
            managed_binding=observed_binding,
        )
        service = P0ReadinessService(
            probe=probe,
            settings=settings,
            database_settings=database,
            attestation=attestation,
            source_attempt_limit=1,
            minimum_available_disk_bytes=_positive_env("CARDBI_P0_MINIMUM_DISK_BYTES", 2**63 - 1),
            maximum_attestation_age=timedelta(
                seconds=_positive_env("CARDBI_P0_MAX_ATTESTATION_AGE_SECONDS", 86400)
            ),
            clock=lambda: datetime.now(UTC),
        )
        return service, engine
    except Exception:
        engine.dispose()
        raise


_STATUS_KEYS = {
    "ordinal",
    "source_resource_id",
    "institution_id",
    "business_date",
    "control_state",
    "formal_launch_consumed",
    "source_effect",
    "raw_state",
    "input_state",
    "derived_state",
    "source_attempt_count",
    "contained_child_launch_count",
    "cli_row_count",
    "cli_total_rows",
    "parsed_row_count",
    "manifest_raw_row_count",
    "input_raw_count",
    "input_parsed_count",
    "accepted_count",
    "duplicate_count",
    "conflict_count",
    "quarantined_count",
    "raw_identity",
    "input_identity",
    "run_identity",
    "cli_artifact_sha256",
    "cli_version",
    "attestation_version",
    *P0CapabilityBinding.__dataclass_fields__,
}
_SUMMARY_KEYS = {
    "unit_count",
    "formal_launch_consumed_count",
    "raw_complete_count",
    "input_committed_count",
    "halted_count",
    "intent_count",
    "continuation_count",
}


def _projection_report(
    rows: Sequence[dict[str, object]], summary: dict[str, object]
) -> P0CapabilityReport:
    if not rows:
        if set(summary) != _SUMMARY_KEYS or any(
            type(v) is not int or v != 0 for v in summary.values()
        ):
            raise ValueError("p0.contradictory_empty_projection")
        return build_report(P0_MANIFEST_V1, None)
    if len(rows) != 14 or set(summary) != _SUMMARY_KEYS:
        raise ValueError("p0.invalid_projection")
    units: list[P0UnitReport] = []
    for row, scope in zip(rows, P0_MANIFEST_V1.units, strict=True):
        if (
            set(row) != _STATUS_KEYS
            or type(row["ordinal"]) is not int
            or row["ordinal"] != scope.ordinal
            or row["source_resource_id"] != scope.batch_identity.source_resource_id
            or row["institution_id"] != scope.batch_identity.institution_id
            or row["business_date"] != scope.batch_identity.business_date
            or row["control_state"] not in {"registered", "halted", "complete"}
            or type(row["formal_launch_consumed"]) is not int
            or row["formal_launch_consumed"] not in {0, 1}
        ):
            raise ValueError("p0.invalid_projection_scope")
        state = row["derived_state"]
        if state not in {
            "not_attempted",
            "source_attempted",
            "raw_complete",
            "input_committed",
            "failed",
            "unresolved",
        }:
            raise ValueError("p0.invalid_projection_state")
        consumed = row["formal_launch_consumed"] == 1
        try:
            source = SourceEffect(cast(str, row["source_effect"]))
            raw = RawState(cast(str, row["raw_state"]))
            input_state = InputState(cast(str, row["input_state"]))
        except (TypeError, ValueError) as error:
            raise ValueError("p0.invalid_projection_state") from error
        if consumed != (source is not SourceEffect.NOT_ATTEMPTED):
            raise ValueError("p0.contradictory_projection")
        counts = P0Counts(
            cast(int | None, row["cli_row_count"]),
            cast(int | None, row["cli_total_rows"]),
            cast(int | None, row["parsed_row_count"]),
            cast(int | None, row["manifest_raw_row_count"]),
            cast(int | None, row["accepted_count"]),
            cast(int | None, row["duplicate_count"]),
            cast(int | None, row["conflict_count"]),
            cast(int | None, row["quarantined_count"]),
        )
        input_raw = row["input_raw_count"]
        input_parsed = row["input_parsed_count"]
        for value in (input_raw, input_parsed):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("p0.invalid_projection_counts")
        input_values = (
            input_raw,
            input_parsed,
            counts.accepted_count,
            counts.duplicate_count,
            counts.conflict_count,
            counts.quarantined_count,
        )
        if input_state is InputState.ABSENT and any(value is not None for value in input_values):
            raise ValueError("p0.input_counts_without_attempt")
        if any(value is not None for value in input_values):
            if not all(value is not None for value in input_values):
                raise ValueError("p0.partial_input_counts")
            assert input_parsed is not None
            if sum(cast(int, value) for value in input_values[2:]) != input_parsed:
                raise ValueError("p0.unreconciled_input_counts")
        if input_state is InputState.COMMITTED and (
            input_raw != counts.raw_count or input_parsed != counts.parsed_count
        ):
            raise ValueError("p0.input_raw_mismatch")
        campaign = (
            CampaignState.OPEN
            if row["control_state"] == "registered"
            else CampaignState(cast(str, row["control_state"]))
        )
        unit = P0UnitReport(
            scope.ordinal,
            source,
            raw,
            input_state,
            campaign,
            counts,
            raw_identity=cast(str | None, row["raw_identity"]),
            input_identity=cast(str | None, row["input_identity"]),
            run_identity=cast(str | None, row["run_identity"]),
            cli_artifact_sha256=cast(str | None, row["cli_artifact_sha256"]),
            cli_version=cast(str | None, row["cli_version"]),
            managed_binding=binding_from_row(row),
            formal_launch_consumed=consumed,
            source_attempt_count=cast(int | None, row["source_attempt_count"]),
            contained_child_launch_count=cast(int | None, row["contained_child_launch_count"]),
        )
        if unit.display_state != state:
            raise ValueError("p0.contradictory_projection")
        units.append(unit)
    expected = {
        "unit_count": 14,
        "formal_launch_consumed_count": sum(row["formal_launch_consumed"] == 1 for row in rows),
        "raw_complete_count": sum(u.raw_state is RawState.COMPLETE for u in units),
        "input_committed_count": sum(u.input_state is InputState.COMMITTED for u in units),
        "halted_count": sum(u.campaign_state is CampaignState.HALTED for u in units),
        "intent_count": sum(u.run_identity is not None for u in units),
    }
    for name, value in summary.items():
        if type(value) is not int or value < 0 or (name in expected and value != expected[name]):
            raise ValueError("p0.contradictory_summary")
    return build_report(P0_MANIFEST_V1, tuple(units))


class _Runtime:
    """Assembly boundary; construction does not connect to a database."""

    def __init__(self, role: DatabaseRole) -> None:
        self.role = role
        _evidence_root()

    def close(self) -> None:
        pass  # Each command disposes all owned engines in its own finally block.

    def readiness(self) -> dict[str, object]:
        service, engine = _readiness_service()
        try:
            return readiness_payload(service.check(P0_MANIFEST_V1))
        finally:
            engine.dispose()

    def report(self) -> P0CapabilityReport:
        from sqlalchemy.exc import DBAPIError

        engine = create_mysql_engine(_database(DatabaseRole.OPERATOR))
        try:
            with engine.connect().execution_options(
                isolation_level="REPEATABLE READ"
            ) as connection:
                connection.exec_driver_sql("START TRANSACTION READ ONLY")
                status = connection.exec_driver_sql(
                    "CALL inspect_p0_campaign_status(%s,%s)",
                    (P0_MANIFEST_V1.campaign_id, P0_MANIFEST_V1.manifest_sha256),
                )
                try:
                    rows = [dict(row) for row in status.mappings().all()]
                finally:
                    status.close()
                result = connection.exec_driver_sql(
                    "CALL inspect_p0_campaign_report(%s,%s)",
                    (P0_MANIFEST_V1.campaign_id, P0_MANIFEST_V1.manifest_sha256),
                )
                try:
                    summaries = result.mappings().all()
                finally:
                    result.close()
                connection.rollback()
                if len(summaries) != 1:
                    raise ValueError("p0.invalid_summary")
                return _projection_report(rows, dict(summaries[0]))
        except DBAPIError:
            return build_report(P0_MANIFEST_V1, None)
        finally:
            engine.dispose()

    def execute_next(self) -> tuple[ExitCode, dict[str, object]]:
        service, operator_engine = _readiness_service()
        collector_engine = None
        try:
            decision = service.check(P0_MANIFEST_V1, renewed=True)
            if (
                not decision.ready
                or decision.attestation_version != 2
                or type(decision.managed_binding) is not P0CapabilityBinding
            ):
                return ExitCode.NOT_READY, {"ordinal": None, "display_state": "unresolved"}
            # Only this branch may load credentials and execution modules.
            import time
            from cardbi.connector.smartbi.ledger import create_mysql_extraction_ledger
            from cardbi.connector.smartbi.package import RawPackagePublisher
            from cardbi.connector.smartbi.bindings import existing_profile, artifact_inspector
            from cardbi.p0.profile_evidence import ApprovedP0ProfileBinding
            from cardbi.connector.smartbi.service import SmartBiCliExtractor
            from cardbi.connector.smartbi.settings import SmartBiSettings
            from cardbi.p0.coordinator import (
                P0ActionKind,
                P0Coordinator,
                P0CoordinatorConflictError,
                P0CoordinatorExecutionError,
                P0CoordinatorIntegrityError,
            )
            from cardbi.p0.repository import P0CampaignRepository

            settings = SmartBiSettings.from_env()
            inspector = artifact_inspector(settings)
            settings = replace(settings, approved_tool_version=inspector.inspect().reported_version)
            database = _database(DatabaseRole.COLLECTOR)
            collector_engine = create_mysql_engine(database)
            repository = P0CampaignRepository(collector_engine)
            extractor = SmartBiCliExtractor(
                settings=settings,
                profile_binding=ApprovedP0ProfileBinding(
                    existing_profile(settings), decision.managed_binding
                ),
                artifact_inspector=inspector,
                ledger=create_mysql_extraction_ledger(
                    collector_engine,
                    initial_checkpoint_date=P0_MANIFEST_V1.units[0].batch_identity.business_date,
                    max_attempts=database.retry_count + 1,
                    backoff_seconds=database.retry_backoff_ms / 1000,
                    sleeper=time.sleep,
                ),
                publisher=RawPackagePublisher(
                    staging_root=settings.staging_root,
                    raw_root=settings.raw_root,
                    max_data_bytes=_positive_env("CARDBI_MAX_PACKAGE_BYTES", 2**63 - 1),
                ),
                clock=lambda: datetime.now(UTC),
            )
            coordinator = P0Coordinator(
                manifest=P0_MANIFEST_V1,
                repository=repository,
                extractor=extractor,
                settings=settings,
                readiness=service,
            )
            try:
                outcome = coordinator.execute_next(
                    P0_MANIFEST_V1.campaign_id, P0_MANIFEST_V1.manifest_sha256
                )
            except P0CoordinatorConflictError:
                return ExitCode.STOPPED, {"ordinal": None, "display_state": "failed"}
            except P0CoordinatorIntegrityError:
                return ExitCode.UNRESOLVED, {"ordinal": None, "display_state": "unresolved"}
            except P0CoordinatorExecutionError:
                return ExitCode.FAILED, {"ordinal": None, "display_state": "failed"}
            code, state = {
                P0ActionKind.INGEST_RAW: (ExitCode.SUCCESS, "raw_complete"),
                P0ActionKind.COMPLETE: (ExitCode.SUCCESS, "input_committed"),
                P0ActionKind.STOPPED: (ExitCode.STOPPED, "failed"),
                P0ActionKind.UNRESOLVED: (ExitCode.UNRESOLVED, "unresolved"),
                P0ActionKind.EXECUTE_SOURCE: (ExitCode.FAILED, "failed"),
            }[outcome.kind]
            return code, {"ordinal": outcome.ordinal, "display_state": state}
        finally:
            operator_engine.dispose()
            if collector_engine is not None:
                collector_engine.dispose()

    def ingest(self, ordinal: int) -> tuple[ExitCode, dict[str, object]]:
        import time
        from cardbi.p0.ingestion import P0IngestionService, P0InputIntegrityError, P0InputStatus
        from cardbi.p0.repository import P0CampaignRepository
        from cardbi.persistence.service import InputCommitService

        raw_root = Path(os.environ.get("CARDBI_SMARTBI_RAW_ROOT", ""))
        _check_components(raw_root)
        settings = _database(DatabaseRole.INGESTION)
        engine = create_mysql_engine(settings)
        commits = None
        try:
            commits = InputCommitService.from_ingestion_settings(settings, sleeper=time.sleep)
            service = P0IngestionService(
                manifest=P0_MANIFEST_V1,
                repository=P0CampaignRepository(engine),
                input_commit_service=commits,
                raw_root=raw_root,
                max_data_bytes=_positive_env("CARDBI_MAX_PACKAGE_BYTES", 2**63 - 1),
            )
            outcome = service.commit_unit(P0_MANIFEST_V1.campaign_id, ordinal)
            if outcome.status is P0InputStatus.INPUT_COMMITTED:
                return ExitCode.UNRESOLVED, {"ordinal": ordinal, "display_state": "unresolved"}
            if outcome.status is P0InputStatus.REJECTED:
                return ExitCode.FAILED, {"ordinal": ordinal, "display_state": "raw_complete"}
            return ExitCode.SUCCESS, {"ordinal": ordinal, "display_state": "input_committed"}
        except P0InputIntegrityError:
            return ExitCode.UNRESOLVED, {"ordinal": ordinal, "display_state": "unresolved"}
        finally:
            if commits is not None:
                commits.close()
            engine.dispose()


def _report_exit(report: P0CapabilityReport) -> ExitCode:
    if report.campaign_state is CampaignState.UNKNOWN:
        return ExitCode.UNRESOLVED
    if report.campaign_state is CampaignState.HALTED:
        return ExitCode.STOPPED
    if any(u.display_state == "unresolved" for u in report.units):
        return ExitCode.UNRESOLVED
    if any(u.display_state == "failed" for u in report.units):
        return ExitCode.FAILED
    return ExitCode.SUCCESS


def _emit(command: str, code: ExitCode, payload: dict[str, object]) -> None:
    print(
        json.dumps(
            {
                "schema_version": 1,
                "event": "P0_RESULT",
                "command": command,
                "exit_code": int(code),
                "payload": payload,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    )


def _error(command: str, code: ExitCode, reason: str) -> int:
    print(
        json.dumps(
            {
                "schema_version": 1,
                "event": "P0_ERROR",
                "command": command,
                "exit_code": int(code),
                "safe_error_code": reason,
            },
            separators=(",", ":"),
        ),
        file=sys.stderr,
    )
    return int(code)


def _validate_readiness_payload(payload: dict[str, object]) -> None:
    if set(payload) != {
        "ready",
        "capability_state",
        "readiness_sha256",
        "attestation_sha256",
        "finding_codes",
        "unit_count",
        "census",
    }:
        raise ValueError("p0.invalid_readiness_payload")
    if type(payload["ready"]) is not bool or payload["capability_state"] not in {
        "available",
        "unavailable",
    }:
        raise ValueError("p0.invalid_readiness_state")
    allowed_codes = {
        "campaign_scope",
        "existing_effect",
        "retry_policy",
        "cli_identity",
        "capability_binding",
        "cli_expired",
        "credential_expired",
        "managed_roots",
        "attestation_freshness",
        "database_identity",
        "database_tls",
        "schema",
        "grants",
        "disk",
        "approval_missing",
        "approval_mismatch",
        "probe_unavailable",
    }
    findings = payload["finding_codes"]
    if type(findings) is not list or any(
        type(v) is not str or v not in allowed_codes for v in findings
    ):
        raise ValueError("p0.invalid_readiness_findings")
    for name in ("readiness_sha256", "attestation_sha256"):
        value = payload[name]
        if value is not None and (
            type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None
        ):
            raise ValueError("p0.invalid_readiness_digest")
    unavailable = payload["capability_state"] == "unavailable"
    census = payload["census"]
    if unavailable:
        if (
            payload["ready"]
            or census is not None
            or payload["unit_count"] is not None
            or payload["readiness_sha256"] is not None
        ):
            raise ValueError("p0.unknown_census_must_be_null")
    else:
        if type(payload["unit_count"]) is not int or not 0 <= payload["unit_count"] <= 14:
            raise ValueError("p0.invalid_readiness_scope")
        if type(census) is not dict or set(census) != {
            "source_units",
            "source_attempts",
            "contained_child_launches",
            "packages",
            "input_versions",
            "execution_intents",
        }:
            raise ValueError("p0.invalid_census")
        if any(type(v) is not int or not 0 <= v <= 2**63 - 1 for v in census.values()):
            raise ValueError("p0.invalid_census_count")
    if payload["ready"] and (
        findings
        or unavailable
        or payload["unit_count"] != 14
        or payload["readiness_sha256"] is None
        or payload["attestation_sha256"] is None
    ):
        raise ValueError("p0.contradictory_ready")


def main(
    argv: Sequence[str] | None = None,
    *,
    backend_factory: Callable[[DatabaseRole], OperationsBackend] = _Runtime,
) -> int:
    command = "invalid"
    backend = None
    try:
        args = _arguments(argv)
        command = args.command
        target = _output_path(args.output, command) if command in {"manifest", "report"} else None
        role = (
            DatabaseRole.COLLECTOR
            if command == "execute-next"
            else DatabaseRole.INGESTION
            if command == "ingest"
            else DatabaseRole.OPERATOR
        )
        declared = os.environ.get("CARDBI_P0_ROLE")
        if command != "manifest" and declared is not None and declared != role.value:
            raise ValueError("p0.wrong_role")
    except Exception:
        return _error("invalid", ExitCode.INVALID, "INVALID_ARGUMENT")
    try:
        if command == "manifest":
            assert target is not None
            _write_output(target, P0_MANIFEST_V1.to_json_bytes())
            _emit(
                command,
                ExitCode.SUCCESS,
                {
                    "campaign_id": P0_MANIFEST_V1.campaign_id,
                    "manifest_sha256": P0_MANIFEST_V1.manifest_sha256,
                },
            )
            return ExitCode.SUCCESS
        backend = backend_factory(role)
        if backend.role is not role:
            return _error(command, ExitCode.INVALID, "WRONG_ROLE")
        if command == "readiness":
            payload = backend.readiness()
            _validate_readiness_payload(payload)
            code = ExitCode.SUCCESS if payload["ready"] is True else ExitCode.NOT_READY
        elif command in {"status", "report"}:
            report = backend.report()
            if type(report) is not P0CapabilityReport:
                raise ValueError("p0.invalid_report")
            payload = report.mapping()
            code = _report_exit(report)
            if command == "report":
                assert target is not None
                _write_output(
                    target,
                    report.to_json_bytes()
                    if target.suffix == ".json"
                    else report.to_markdown().encode("utf-8"),
                )
        else:
            code, payload = (
                backend.execute_next()
                if command == "execute-next"
                else backend.ingest(int(args.ordinal))
            )
            if (
                type(code) is not ExitCode
                or set(payload) != {"ordinal", "display_state"}
                or (
                    payload["ordinal"] is not None
                    and (type(payload["ordinal"]) is not int or not 1 <= payload["ordinal"] <= 14)
                )
                or payload["display_state"]
                not in {
                    "not_attempted",
                    "source_attempted",
                    "raw_complete",
                    "input_committed",
                    "failed",
                    "unresolved",
                }
            ):
                raise ValueError("p0.invalid_outcome")
        _emit(command, code, payload)
        return int(code)
    except _BoundaryError as error:
        return _error(command, error.code, "NOT_READY")
    except KeyboardInterrupt:
        return _error(command, ExitCode.UNRESOLVED, "INTERRUPTED")
    except Exception:
        return _error(command, ExitCode.INTERNAL, "INTERNAL")
    finally:
        if backend is not None:
            try:
                backend.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
