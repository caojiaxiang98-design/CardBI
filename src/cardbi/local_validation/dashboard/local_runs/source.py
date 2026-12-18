"""Worker-only bridge to the existing one-shot, contained personal CLI runner."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import json
import re
from typing import Any, cast
from uuid import uuid4
from sqlalchemy.engine import make_url

from cardbi.ingestion.card_order2.schema import CARD_ORDER2_DEDUP_VERSION, CARD_ORDER2_PARSER_VERSION
from cardbi.local_validation.contracts import (
    LocalAttempt, LocalAttemptState, LocalErrorCode, LocalLaunchKey, LocalReuseKey, LocalRunContext,
)
from cardbi.contracts.report_input import BuildMode
from cardbi.connector.smartbi.command import resolve_source_resource_id
from cardbi.local_validation.observed_export import ObservedExport, load_observed_export
from cardbi.local_validation.ports import LocalJobRepository
from cardbi.local_validation.settings import LocalReportReadSettings, LocalSettings
from cardbi.local_validation.source import PersonalLocalSourceRunner


class LaunchLedger:
    """Narrow source budget adapter; evidence still records the actual attempt."""

    def __init__(self, repository: Any, attempt: LocalAttempt) -> None:
        self.repository, self.attempt = repository, attempt

    def reserve_launch(self, attempt_id: str, owner: str) -> LocalAttempt:
        if attempt_id != self.attempt.attempt_id:
            raise ValueError("INVALID_SOURCE_ATTEMPT")
        row = self.repository.reserve_launch(attempt_id, owner)
        reserved = row["reserved_at_utc"]
        if isinstance(reserved, str):
            reserved = datetime.fromisoformat(reserved.replace("Z", "+00:00"))
        if reserved.tzinfo is None:
            reserved = reserved.replace(tzinfo=UTC)
        return replace(self.attempt, state=LocalAttemptState.LAUNCH_RESERVED,
                       reserved_at_utc=reserved)

    def record_launch(self, attempt_id: str, owner: str, event: Any) -> None:
        if attempt_id != self.attempt.attempt_id:
            raise ValueError("INVALID_SOURCE_ATTEMPT")
        self.repository.event(attempt_id, owner, event.kind.value)


def profile_generation(settings: LocalSettings) -> str:
    """Read the qualified binding digest, not the operator's generation seed.

    This reads the project's cached attestation only, never CLI login contents.
    The source runner still repeats its own current profile preflight before launch.
    """
    from cardbi.local_validation.dashboard.qualification import DashboardQualificationReader
    url = make_url(settings.worker_dsn)
    proof = DashboardQualificationReader(
        LocalReportReadSettings(settings.storage_root, settings.report_root, settings.policy),
        f"{url.host}:{url.port}/{url.database}",
    ).current()
    if (proof is None or proof.binding.artifact_sha256 != settings.executable_sha256
            or proof.binding.capability_sha256 != settings.capability_profile_sha256):
        raise ValueError("PLAN_STALE")
    return proof.binding.binding_generation


def attempt_for(settings: LocalSettings, run: dict[str, Any], unit: dict[str, Any], *,
                binding_generation: str | None = None) -> LocalAttempt:
    day = unit["business_date"]
    if isinstance(day, str):
        day = date.fromisoformat(day)
    confirmed = run["created_at_utc"]
    if isinstance(confirmed, str):
        confirmed = datetime.fromisoformat(confirmed.replace("Z", "+00:00"))
    if confirmed.tzinfo is None:
        confirmed = confirmed.replace(tzinfo=UTC)
    return LocalAttempt(
        unit["attempt_id"], run["run_id"],
        LocalReuseKey(LocalLaunchKey(BuildMode.LOCAL_NONFORMAL, "card_order2.v1",
                                     unit["institution_id"], day),
                      binding_generation or profile_generation(settings), settings.executable_sha256,
                      settings.capability_profile_sha256, CARD_ORDER2_PARSER_VERSION,
                      CARD_ORDER2_DEDUP_VERSION),
        unit.get("ordinal", 0), LocalAttemptState.PLANNED, settings.policy.timeout_seconds,
        run["actor_ref"], confirmed,
    )


def collect_unit(
    settings: LocalSettings, repository: Any, run: dict[str, Any], unit: dict[str, Any],
    *, lease_valid: Any, cancellation_requested: Any,
) -> ObservedExport:
    attempt = attempt_for(settings, run, unit)
    ledger = LaunchLedger(repository, attempt)
    context = LocalRunContext(run["owner"], run["fence"], uuid4().hex,
                              datetime.now(UTC) + timedelta(seconds=settings.policy.timeout_seconds),
                              settings.policy)
    runner = PersonalLocalSourceRunner(
        settings, cast(LocalJobRepository, ledger), cancellation_requested=cancellation_requested,
        lease_valid=lease_valid,
    )
    evidence = runner.run(attempt, context)
    # These observations are a distinct path, never a full-input receipt.
    # Real process failure, cancellation, timeout and uncertain cleanup dominate.
    if (evidence.exit_code != 0 or evidence.timed_out or evidence.cancel_requested
            or not evidence.cleanup.containment_verified
            or evidence.cleanup.active_process_count != 0
            or evidence.safe_error not in (None, LocalErrorCode.SOURCE_INCOMPLETE)
            or not lease_valid() or cancellation_requested()):
        raise ValueError("SOURCE_FAILED")
    return load_observed_export(settings.evidence_root / attempt.attempt_id,
                                expected_output=settings.temp_root / (attempt.attempt_id + ".csv"))


def reusable_unit(
    settings: LocalSettings, institution: str, business_date: str, actor_ref: str,
    *, attempt_id: str | None = None,
) -> ObservedExport | None:
    """Reuse only a same-account, same-binding, byte-validated existing file.

    No source access and no state rewriting. Never pick by filename alone.
    """
    if attempt_id is not None and re.fullmatch(r"[0-9a-f]{32}", attempt_id) is None:
        return None
    generation = profile_generation(settings)
    roots = (settings.evidence_root / attempt_id,) if attempt_id else tuple(
        path for path in settings.evidence_root.iterdir() if path.is_dir()
    )
    if len(roots) > 2000:
        raise ValueError("EVIDENCE_CATALOG_LIMIT")
    for path in sorted(roots, reverse=True):
        try:
            if re.fullmatch(r"[0-9a-f]{32}", path.name) is None:
                continue
            record_path = path / "record.json"
            if path.is_symlink() or record_path.stat().st_size > 65_536:
                continue
            record = json.loads(record_path.read_bytes())
            request, binding = record["request"], record["binding"]
            reuse = binding["reuse_key"]
            finished = datetime.fromisoformat(record["outcome"]["finished_at_utc"].replace("Z", "+00:00"))
            if (request["institution_id"] != institution
                    or request["start_date"] != business_date
                    or request["end_date"] != business_date
                    or request["account_key"] != settings.policy.account_key
                    or request["resource_id"] != resolve_source_resource_id("card_order2.v1")
                    or binding["confirmed_by"] != actor_ref
                    or finished.tzinfo is None
                    or datetime.now(UTC) - finished > timedelta(days=settings.policy.data_retention_days)
                    or finished > datetime.now(UTC) + timedelta(minutes=5)
                    or reuse["binding_generation"] != generation
                    or reuse["artifact_sha256"] != settings.executable_sha256
                    or reuse["capability_sha256"] != settings.capability_profile_sha256):
                continue
            from cardbi.local_validation.dashboard.observed_catalog import _directories
            with _directories(path):
                loaded = load_observed_export(path, expected_output=settings.temp_root / (path.name + ".csv"))
                if (loaded.batch.institution_id == institution
                        and loaded.batch.business_date.isoformat() == business_date):
                    return loaded
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None
