from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable

from sqlalchemy import Engine, text

from cardbi.connector import ExtractionRequest, ExtractionResult, ExtractionStatus
from cardbi.connector.smartbi.ledger import (
    _ExtractionLedgerRepository,
    ExtractionLedgerService,
    PackageEvidence,
)
from cardbi.connector.smartbi.events import (
    ExtractionStage,
    ExtractionState,
    SmartBiExtractionEvent,
    SmartBiHealthEvent,
)
from cardbi.connector.smartbi.result import SmartBiToolHealth
from cardbi.connector.smartbi.package import RawPackagePublisher
from cardbi.connector.smartbi.artifact import SmartBiArtifactInspector
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile, SmartBiProfileMode
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
from cardbi.connector.smartbi.runner import SmartBiProcessRunner, _popen
from cardbi.connector.smartbi.service import BoundedRetryPolicy, SmartBiCliExtractor
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.pipeline import (
    CardOrder2IngestionResult,
    ingest_verified_card_order2,
)
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMN_INDEX
from cardbi.ingestion.raw_verifier import (
    RawPackageVerificationError,
    VerifiedRawPackage,
    verify_raw_package,
)
from cardbi.persistence.mapping import InputCommitAttemptMetadata, build_input_commit_command
from cardbi.persistence.models import InputCommitResult
from cardbi.persistence.repository import MySqlInputCommitRepository
from cardbi.observability.safe_events import InstitutionAlias, SourceAlias


RESOURCE_ID = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"
BUSINESS_DATE = date(2026, 8, 1)
INSTITUTION = "101590000109"
SECRET_MARKERS = ("synthetic-private-account", "DO-NOT-LEAK")
EVENT_RUN_ID = "01K6MN9Q000000000000000000"
EXTRACTION_EVENT_KEYS = {
    "run_id",
    "source_alias",
    "institution_alias",
    "business_date",
    "state",
    "stage",
    "attempt",
    "duration_ms",
    "raw_row_count",
    "safe_error_code",
}
HEALTH_EVENT_KEYS = {
    "run_id",
    "source_alias",
    "institution_alias",
    "business_date",
    "state",
    "tool_version",
    "tool_expiry_state",
    "credential_expiry_state",
    "checkpoint_age_seconds",
    "disk_status",
    "consecutive_transient_failures",
    "safe_error_code",
    "alert_codes",
}


@dataclass(frozen=True, slots=True)
class Execution:
    result: ExtractionResult
    request: ExtractionRequest
    invocations: int
    package_directories: tuple[Path, ...]
    profile_directories: tuple[Path, ...]


class _Clock:
    def __init__(self) -> None:
        self._value = datetime(2026, 10, 6, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self._value += timedelta(milliseconds=10)
        return self._value

    def advance(self, seconds: float) -> None:
        self._value += timedelta(seconds=seconds)


class AdapterHarness:
    max_attempts = 2

    def __init__(self, root: Path, engine: Engine) -> None:
        self.root = root
        self.engine = engine
        self.fake_cli = (Path(__file__).parents[2] / "fixtures" / "fake_smartbi_cli.py").resolve()
        if self.fake_cli.parts[-3:] != ("tests", "fixtures", "fake_smartbi_cli.py"):
            raise RuntimeError("fake executable is outside the committed fixture path")
        self.raw = root / "raw"
        self.staging = root / "staging"
        self.temporary = root / "temporary"
        for directory in (self.raw, self.staging, self.temporary):
            directory.mkdir()
        self.profile_home = root / "existing-profile"
        profile = self.profile_home / ".smartbiaic"
        profile.mkdir(parents=True)
        self.profile_config = profile / "config.json"
        self.profile_config.write_bytes(b"synthetic-opaque-encrypted-provisioning")
        self.capability = SmartBiCliCapabilityProfile(
            1,
            "smartbi-native-query-v1",
            "business-view-query-v1",
            "native-ok-data-meta-v1",
            "explicit-limit-zero-v1",
            "exact-card-order2-header-detect-v1",
            "cli-existing-encrypted-profile-v1",
        )
        self.capability_path = root / "capability.json"
        self.capability_path.write_bytes(self.capability.canonical_bytes())
        self.counter = root / "external-invocation-counter.txt"
        self.child_pids = root / "external-child-pids.txt"
        self.invocation_audit = root / "external-invocation-audit.jsonl"
        self._scenario = "valid"
        self._clock = _Clock()
        self._verification_failure_armed = False
        self._settings = SmartBiSettings(
            executable=self.fake_cli,
            raw_root=self.raw,
            staging_root=self.staging,
            temp_root=self.temporary,
            node_id="test-node",
            timeout_seconds=1,
            max_attempts=self.max_attempts,
            lease_seconds=30,
            capability_profile_path=self.capability_path,
            capability_profile_sha256=self.capability.sha256,
            profile_mode=SmartBiProfileMode.MANAGED_SERVICE,
            profile_root=self.profile_home,
            account_key="synthetic-private-account",
            approved_tool_version="future-synthetic-2099.1",
            tool_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            credential_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            executable_sha256=hashlib.sha256(self.fake_cli.read_bytes()).hexdigest(),
        )

    def extract(
        self,
        scenario: str,
        *,
        run_id: str,
        fail_first_post_publish_verification: bool = False,
        ledger: ExtractionLedgerService | None = None,
        runner_builder: Callable[[SmartBiCliExtractor, ExistingCliProfileBinding], Any]
        | None = None,
        cancellation_requested: Callable[[], bool] = lambda: False,
    ) -> Execution:
        self._scenario = scenario
        self._verification_failure_armed = (
            self._verification_failure_armed or fail_first_post_publish_verification
        )
        request = self._request(run_id)
        extractor = SmartBiCliExtractor(
            settings=self._settings,
            profile_binding=self._profile_binding(),
            artifact_inspector=self._artifact_inspector(),
            ledger=ledger or self._ledger(),
            publisher=RawPackagePublisher(
                staging_root=self.staging, raw_root=self.raw, max_data_bytes=1_000_000
            ),
            package_verifier=self._verify_for_service,
            retry_policy=BoundedRetryPolicy(
                self.max_attempts, (0.0,), waiter=lambda _seconds, _cancelled: True
            ),
            clock=self._clock,
            runner_factory=self._runner,
            cancellation_requested=cancellation_requested,
        )
        if runner_builder is not None:
            extractor._runner_factory = lambda home: runner_builder(extractor, home)
        else:
            extractor._runner_factory = lambda binding: self._runner(binding, extractor)
        result = extractor.extract(request)
        return Execution(
            result=result,
            request=request,
            invocations=self._invocations(),
            package_directories=tuple(path.parent for path in self.raw.rglob("COMPLETE")),
            profile_directories=tuple(self.temporary.rglob(".smartbiaic")),
        )

    def verify_ingest_commit(
        self, execution: Execution
    ) -> tuple[VerifiedRawPackage, CardOrder2IngestionResult, InputCommitResult]:
        if execution.result.package_directory is None:
            raise AssertionError("execution did not publish a package")
        verified = verify_raw_package(self.raw / execution.result.package_directory, 1, 1_000_000)
        ingestion = ingest_verified_card_order2(verified)
        metadata = InputCommitAttemptMetadata(
            attempt_number=1,
            started_at=execution.result.started_at or self._clock(),
            finished_at=execution.result.finished_at or self._clock(),
            source_alias="card_order2.v1",
            institution_alias="synthetic-institution",
        )
        command = build_input_commit_command(
            ingestion, verified, CARD_ORDER2_COLUMN_INDEX, metadata
        )
        with self.engine.connect() as connection:
            committed = MySqlInputCommitRepository(connection).commit(command)
        return verified, ingestion, committed

    def assert_safe(self, execution: Execution) -> None:
        rendered = repr(execution.result)
        for marker in (*SECRET_MARKERS, str(self.root), str(Path.home())):
            assert marker not in rendered
        assert execution.result.safe_error_code is not None
        assert execution.result.safe_error_code.replace("_", "").isalnum()

    def assert_durable_attempt(self, execution: Execution) -> None:
        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT status,safe_error_code FROM smartbi_extraction_attempt "
                        "WHERE source_run_id=:run_id ORDER BY attempt_id DESC LIMIT 1"
                    ),
                    {"run_id": execution.request.run_id},
                )
                .mappings()
                .one()
            )
        assert row["status"] == "failed"
        assert row["safe_error_code"] == execution.result.safe_error_code

    def ledger_snapshot(self, execution: Execution) -> dict[str, object]:
        with self.engine.connect() as connection:
            unit = (
                connection.execute(
                    text(
                        "SELECT unit_id,status,lease_owner,lease_expires_at_utc,fencing_token "
                        "FROM smartbi_extraction_unit WHERE source_resource_id=:source "
                        "AND institution_id=:institution AND business_date=:business_date"
                    ),
                    {
                        "source": RESOURCE_ID,
                        "institution": INSTITUTION,
                        "business_date": BUSINESS_DATE,
                    },
                )
                .mappings()
                .one()
            )
            attempts = (
                connection.execute(
                    text(
                        "SELECT status,safe_error_code,source_attempt,retry_ordinal,attempt_kind,"
                        "package_candidate_identity,orphan_candidate_name,orphan_kind,"
                        "orphan_location,orphan_state FROM smartbi_extraction_attempt "
                        "WHERE unit_id=:unit ORDER BY attempt_id"
                    ),
                    {"unit": unit["unit_id"]},
                )
                .mappings()
                .all()
            )
            packages = (
                connection.execute(
                    text(
                        "SELECT relative_identity,confirmed_at_utc FROM smartbi_package "
                        "WHERE unit_id=:unit ORDER BY package_id"
                    ),
                    {"unit": unit["unit_id"]},
                )
                .mappings()
                .all()
            )
            checkpoint = (
                connection.execute(
                    text(
                        "SELECT confirmed_business_date,unit_id,updated_at_utc "
                        "FROM smartbi_extraction_checkpoint WHERE source_resource_id=:source "
                        "AND institution_id=:institution"
                    ),
                    {"source": RESOURCE_ID, "institution": INSTITUTION},
                )
                .mappings()
                .one_or_none()
            )
            claimable = connection.execute(
                text(
                    "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE unit_id=:unit "
                    "AND orphan_candidate_name IS NOT NULL AND status='failed' "
                    "AND orphan_state IN ('pending','failed')"
                ),
                {"unit": unit["unit_id"]},
            ).scalar_one()
            recovery_work = connection.execute(
                text(
                    "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE unit_id=:unit "
                    "AND orphan_candidate_name IS NOT NULL "
                    "AND orphan_state IN ('pending','failed','claimed','deleting')"
                ),
                {"unit": unit["unit_id"]},
            ).scalar_one()
        return {
            "unit": dict(unit),
            "attempts": tuple(dict(row) for row in attempts),
            "packages": tuple(dict(row) for row in packages),
            "checkpoint": None if checkpoint is None else dict(checkpoint),
            "claimable_orphans": int(claimable),
            "recovery_work": int(recovery_work),
        }

    def assert_safe_events(self, execution: Execution) -> None:
        result = execution.result
        succeeded = result.status in {ExtractionStatus.PACKAGED, ExtractionStatus.EXTRACTED}
        extraction = (
            SmartBiExtractionEvent(
                run_id=EVENT_RUN_ID,
                source_alias=SourceAlias("source.card-order2-v1"),
                institution_alias=InstitutionAlias("institution.synthetic"),
                business_date=BUSINESS_DATE,
                state=ExtractionState.SUCCEEDED,
                stage=ExtractionStage.CHECKPOINT,
                attempt=result.attempts_used or 1,
                duration_ms=1,
                raw_row_count=result.raw_row_count,
            )
            if succeeded
            else SmartBiExtractionEvent.from_failure(
                run_id=EVENT_RUN_ID,
                source_alias=SourceAlias("source.card-order2-v1"),
                institution_alias=InstitutionAlias("institution.synthetic"),
                business_date=BUSINESS_DATE,
                state=ExtractionState.FAILED,
                stage=ExtractionStage.SOURCE_RESULT,
                attempt=result.attempts_used or 1,
                duration_ms=1,
                failure=result.safe_error_code,
            )
        )
        tool_health = None
        if result.source_tool_version is not None and result.source_tool_expires_at is not None:
            tool_health = SmartBiToolHealth(
                tool_name="smartbiaic",
                tool_version=result.source_tool_version,
                tool_expires_at=result.source_tool_expires_at,
                credential_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            )
        health = SmartBiHealthEvent.evaluate(
            run_id=EVENT_RUN_ID,
            source_alias=SourceAlias("source.card-order2-v1"),
            institution_alias=InstitutionAlias("institution.synthetic"),
            business_date=BUSINESS_DATE,
            now=datetime(2026, 10, 6, tzinfo=UTC),
            tool_health=tool_health,
            checkpoint_at=datetime(2026, 10, 6, tzinfo=UTC) if succeeded else None,
            last_success_at=datetime(2026, 10, 6, tzinfo=UTC) if succeeded else None,
            disk_free_bytes=90,
            disk_total_bytes=100,
            consecutive_transient_failures=0,
            failure=None if succeeded else result.safe_error_code,
        )
        payloads = (extraction.as_dict(), health.as_dict())
        expected_extraction = EXTRACTION_EVENT_KEYS.copy()
        if succeeded:
            expected_extraction.remove("safe_error_code")
        else:
            expected_extraction.remove("raw_row_count")
        assert set(payloads[0]) == expected_extraction
        expected_health = HEALTH_EVENT_KEYS - ({"tool_version"} if tool_health is None else set())
        if succeeded:
            expected_health.remove("safe_error_code")
        else:
            expected_health.remove("checkpoint_age_seconds")
        assert set(payloads[1]) == expected_health
        rendered = json.dumps(payloads, ensure_ascii=False, sort_keys=True)
        forbidden = (
            *SECRET_MARKERS,
            str(self.root),
            str(Path.home()),
            str(self.fake_cli),
            RESOURCE_ID,
            INSTITUTION,
            "411111",
            "202608012158",
            "businessView",
            "--param",
            "stdout",
            "stderr",
        )
        for marker in forbidden:
            assert marker not in rendered

    def assert_durable_confirmation(self, execution: Execution) -> None:
        with self.engine.connect() as connection:
            confirmed = connection.execute(
                text(
                    "SELECT COUNT(*) FROM smartbi_package p JOIN smartbi_extraction_unit u "
                    "ON u.unit_id=p.unit_id WHERE u.institution_id=:institution "
                    "AND p.confirmed_at_utc IS NOT NULL"
                ),
                {"institution": INSTITUTION},
            ).scalar_one()
        assert confirmed == 1

    def assert_no_real_invocation(self) -> None:
        source = self.fake_cli.read_text(encoding="utf-8")
        assert "import socket" not in source
        assert "requests" not in source
        assert "urllib" not in source
        assert RESOURCE_ID in source

    def assert_children_cleaned(self) -> None:
        pids = tuple(
            int(value) for value in self.child_pids.read_text(encoding="ascii").splitlines()
        )
        assert len(pids) == self._invocations() > 0
        assert len(set(pids)) == len(pids)
        for pid in pids:
            self._assert_pid_gone(pid)

    def _assert_pid_gone(self, pid: int) -> None:
        if sys.platform == "win32":
            completed = subprocess.run(
                ("tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"),
                capture_output=True,
                check=False,
                timeout=5,
            )
            assert str(pid).encode("ascii") not in completed.stdout
        else:
            completed = subprocess.run(
                ("ps", "-p", str(pid), "-o", "pid="),
                capture_output=True,
                check=False,
                timeout=5,
            )
            assert completed.stdout.strip() == b""

    def assert_no_late_package_mutation(self) -> None:
        before = self._raw_fingerprint()
        time.sleep(0.5)
        assert self._raw_fingerprint() == before

    def _raw_fingerprint(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (path.relative_to(self.raw).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
            for path in sorted(self.raw.rglob("*"))
            if path.is_file()
        )

    def _request(self, run_id: str) -> ExtractionRequest:
        identity = BatchIdentity(RESOURCE_ID, INSTITUTION, BUSINESS_DATE)
        return ExtractionRequest(
            identity,
            run_id,
            1,
            {
                "source_alias": "card_order2.v1",
                "institution_id": INSTITUTION,
                "start_date": BUSINESS_DATE.isoformat(),
                "end_date": BUSINESS_DATE.isoformat(),
            },
        )

    def _ledger(self) -> ExtractionLedgerService:
        return ExtractionLedgerService(
            lambda: _ExtractionLedgerRepository(self.engine, initial_checkpoint_date=BUSINESS_DATE),
            max_attempts=2,
            backoff_seconds=0,
            sleeper=lambda _seconds: None,
        )

    def _profile_binding(self) -> ExistingCliProfileBinding:
        return ExistingCliProfileBinding(
            self.profile_home,
            self._settings.account_key,
            SmartBiProfileMode.MANAGED_SERVICE,
            "cli-existing-encrypted-profile-v1",
            # Synthetic ACL evidence only; real Windows ACL enforcement has separate tests.
            acl_verifier=lambda _: True,
        )

    def _artifact_inspector(self) -> SmartBiArtifactInspector:
        return SmartBiArtifactInspector(
            self.fake_cli,
            self._settings.executable_sha256,
            self.capability_path,
            self._settings.capability_profile_sha256,
            lambda _held, args: self._fixture_version(args),
        )

    def _fixture_version(self, args: tuple[str, ...]) -> bytes:
        if args != ("--version",):
            raise ValueError("fixture version command rejected")
        completed = subprocess.run(
            (sys.executable, str(self.fake_cli), *args),
            capture_output=True,
            timeout=5,
            check=True,
        )
        return completed.stdout

    def _runner(
        self,
        binding: ExistingCliProfileBinding,
        extractor: SmartBiCliExtractor | None = None,
    ) -> SmartBiProcessRunner:
        return SmartBiProcessRunner(
            profile_binding=binding,
            executable=self.fake_cli,
            executable_sha256=self._settings.executable_sha256,
            cancellation_requested=(
                (lambda: extractor._effect_cancelled()) if extractor else (lambda: False)
            ),
            force_termination_requested=(
                (lambda: extractor._force_effect_termination()) if extractor else (lambda: False)
            ),
            launcher=self._launch_fake,
            grace_seconds=0.2,
            force_seconds=0.2,
            reap_seconds=0.2,
            drain_seconds=0.2,
            operation_seconds=0.2,
        )

    def _launch_fake(self, argv: tuple[str, ...], **kwargs: Any) -> Any:
        if Path(argv[0]).resolve() != self.fake_cli:
            raise OSError("non-fixture executable rejected")
        fake_argv = (
            sys.executable,
            str(self.fake_cli),
            *argv[1:],
            "--fake-scenario",
            self._scenario,
            "--fake-counter",
            str(self.counter),
            "--fake-child-pid",
            str(self.child_pids),
            "--fake-audit",
            str(self.invocation_audit),
            "--fake-output-root",
            str(self.staging),
        )
        return _popen(fake_argv, **kwargs)

    def _verify_for_service(self, relative: str) -> PackageEvidence:
        package = self.raw / relative
        if self._verification_failure_armed and (package / "COMPLETE").is_file():
            self._verification_failure_armed = False
            raise RawPackageVerificationError("injected safe verification interruption")
        verified = verify_raw_package(package, 1, 1_000_000)
        row_count = verified.manifest.raw_row_count
        return PackageEvidence(
            relative,
            verified.actual_sha256,
            self._clock(),
            row_count,
            row_count,
            verified.parsed_row_count,
            row_count,
        )

    def _invocations(self) -> int:
        try:
            return int(self.counter.read_text(encoding="ascii"))
        except FileNotFoundError:
            return 0

    def assert_invocation_audit(self, expected_count: int, scenario: str) -> None:
        rows = tuple(
            json.loads(line)
            for line in self.invocation_audit.read_text(encoding="utf-8").splitlines()
        )
        assert len(rows) == expected_count
        for ordinal, row in enumerate(rows, start=1):
            assert row == {
                "fixture": "fake_smartbi_cli.v1",
                "scenario": scenario,
                "business_date": BUSINESS_DATE.isoformat(),
                "count": ordinal,
            }
