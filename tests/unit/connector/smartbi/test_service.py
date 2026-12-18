from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import threading
import time
from typing import Any, Iterator

import pytest

import cardbi.connector.smartbi.service as service_module
from cardbi.connector import ExtractionRequest, ExtractionStatus
from cardbi.connector.smartbi.ledger import (
    Lease,
    LeaseLostError,
    OrphanIdentity,
    OperationalFacts,
    PackageEvidence,
    RecoveryAction,
    UnitIdentity,
)
from cardbi.connector.smartbi.package import PackageError, PackageErrorCode, PackageOrphanIdentity
from cardbi.connector.smartbi.encoding import (
    CsvConversionError,
    CsvConversionErrorCode,
    StagingOrphanIdentity,
)
from cardbi.connector.smartbi.result import SafeExtractionFailure
from cardbi.connector.smartbi.service import (
    BoundedRetryPolicy,
    SmartBiCliExtractor,
    _attempt_identity,
)
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.connector.smartbi.command import build_card_order2_managed_command
from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile, SmartBiProfileMode
from cardbi.connector.smartbi.native_result import NormalizedExtractionResult
from cardbi.contracts import BatchIdentity
from cardbi.persistence.errors import PersistenceErrorCode, SafePersistenceError


@pytest.mark.parametrize("handoff", ["normalization", "snapshot"])
def test_managed_rejects_reserved_output_substitution_at_handoff(
    synthetic_runtime, monkeypatch, handoff
):
    from tests.unit.connector.smartbi.test_probe import SyntheticRunner, replace_at_output_handoff
    from cardbi.connector.smartbi.package import RawPackagePublisher
    from cardbi.operations.smartbi_probe import probe_request

    runtime = synthetic_runtime
    settings = replace(
        runtime.settings, profile_mode=SmartBiProfileMode.MANAGED_SERVICE, max_attempts=2
    )
    settings.staging_root.mkdir()
    settings.raw_root.mkdir()
    ledger = FakeLedger([])
    runner = SyntheticRunner(runtime.now, total=1)
    attacked = []
    original = (
        service_module.normalize_native_result
        if handoff == "normalization"
        else service_module.canonicalize_smartbi_csv
    )

    def substitute(*args, **kwargs):
        attacked.append(True)
        replace_at_output_handoff(args[2] if handoff == "normalization" else args[0], monkeypatch)
        return original(*args, **kwargs)

    extractor = SmartBiCliExtractor(
        settings=settings,
        profile_binding=runtime.binding(SmartBiProfileMode.MANAGED_SERVICE),
        artifact_inspector=runtime.inspector,
        ledger=ledger,
        publisher=RawPackagePublisher(
            staging_root=settings.staging_root, raw_root=settings.raw_root, max_data_bytes=1_000_000
        ),
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
        **(
            {"result_parser": substitute}
            if handoff == "normalization"
            else {"converter": substitute}
        ),
    )
    result = extractor.extract(probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23)))
    assert result.safe_error_code == "SMARTBI_OUTPUT_IDENTITY_MISMATCH", result
    assert attacked == [True]
    assert len(runner.calls) == 1
    assert ledger.acquire_count == 1 and not ledger.confirmed_packages
    assert list(settings.raw_root.iterdir()) == []
    assert not list(settings.staging_root.glob("source-*"))


@pytest.mark.parametrize("total", [1, 50])
def test_managed_native_full_export_publishes_only_complete_v2(synthetic_runtime, total) -> None:
    from tests.unit.connector.smartbi.test_probe import SyntheticRunner
    from cardbi.connector.smartbi.package import RawPackagePublisher
    from cardbi.ingestion.raw_verifier import verify_raw_package
    from cardbi.operations.smartbi_probe import probe_request

    runtime = synthetic_runtime
    settings = replace(runtime.settings, profile_mode=SmartBiProfileMode.MANAGED_SERVICE)
    settings.staging_root.mkdir()
    settings.raw_root.mkdir()
    events = []
    ledger = FakeLedger(events)
    runner = SyntheticRunner(runtime.now, total=total)
    extractor = SmartBiCliExtractor(
        settings=settings,
        profile_binding=runtime.binding(SmartBiProfileMode.MANAGED_SERVICE),
        artifact_inspector=runtime.inspector,
        ledger=ledger,
        publisher=RawPackagePublisher(
            staging_root=settings.staging_root, raw_root=settings.raw_root, max_data_bytes=1_000_000
        ),
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
    )
    request = probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23))
    result = extractor.extract(request)
    assert len(runner.calls) == 1
    assert runner.calls[0].argv[-2:] == ("--limit", "0")
    assert not list(settings.staging_root.glob("source-*"))
    if total == 1:
        assert result.status is ExtractionStatus.PACKAGED, result
        assert result.source_tool_version == "future-synthetic-2099.1"
        package = settings.raw_root / result.package_directory
        verified = verify_raw_package(package, 1, 1_000_000)
        assert verified.manifest.raw_row_count == 1
        import json

        source = json.loads((package / "source-evidence.json").read_bytes())
        assert source["schema_version"] == 2
        assert source["encoding"] == "utf-8"
        assert len(ledger.confirmed_packages) == 1
    else:
        assert result.safe_error_code == "SMARTBI_ROW_COUNT_MISMATCH"
        assert list(settings.raw_root.iterdir()) == []
        assert not ledger.confirmed_packages


def test_managed_rejects_profile_from_different_approved_root(synthetic_runtime) -> None:
    runtime = synthetic_runtime
    settings = replace(
        runtime.settings,
        profile_mode=SmartBiProfileMode.MANAGED_SERVICE,
        profile_root=runtime.settings.profile_root / "other",
    )
    with pytest.raises(ValueError, match="SMARTBI_PROFILE_BINDING_INVALID"):
        SmartBiCliExtractor(
            settings=settings,
            profile_binding=runtime.binding(SmartBiProfileMode.MANAGED_SERVICE),
            artifact_inspector=runtime.inspector,
            ledger=object(),
            publisher=object(),
            clock=lambda: runtime.now,
        )


@pytest.mark.parametrize("drift", ["artifact", "capability", "profile"])
def test_managed_inspections_fail_before_any_ledger_launch(synthetic_runtime, drift) -> None:
    runtime = synthetic_runtime
    settings = replace(runtime.settings, profile_mode=SmartBiProfileMode.MANAGED_SERVICE)
    binding = runtime.binding(SmartBiProfileMode.MANAGED_SERVICE)
    if drift == "artifact":
        settings.executable.write_bytes(b"changed-synthetic-artifact")
    elif drift == "capability":
        settings.capability_profile_path.write_bytes(b"{}")
    else:
        (settings.profile_root / ".smartbiaic" / "config.json").unlink()
    ledger = FakeLedger([])
    extractor = SmartBiCliExtractor(
        settings=settings,
        profile_binding=binding,
        artifact_inspector=runtime.inspector,
        ledger=ledger,
        publisher=object(),
        clock=lambda: runtime.now,
    )
    assert extractor.extract(_request()).safe_error_code == "SMARTBI_MANAGED_BINDING_INVALID"
    assert ledger.acquire_count == 0
    assert ledger.recorded == []


SYNTHETIC_CREDENTIAL = "pass" + "word=top-secret C:\\private --token stdout stderr"
SYNTHETIC_CREDENTIAL_2 = "pass" + "word=top-secret C:\\private --token"
SYNTHETIC_CREDENTIAL_3 = "user"
SYNTHETIC_CREDENTIAL_4 = "password"
SYNTHETIC_CREDENTIAL_5 = "https://smartbi.invalid"

NOW = datetime(2026, 9, 23, 1, tzinfo=UTC)
RESOURCE = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"


def _request(*, rows_attempt: int = 1) -> ExtractionRequest:
    identity = BatchIdentity(RESOURCE, "inst-001", date(2026, 9, 23))
    return ExtractionRequest(
        identity,
        "run-001",
        rows_attempt,
        {
            "source_alias": "card_order2.v1",
            "institution_id": "inst-001",
            "start_date": "2026-09-23",
            "end_date": "2026-09-23",
        },
    )


def _settings(tmp_path: Path, *, attempts: int = 2) -> SmartBiSettings:
    roots = [tmp_path / name for name in ("raw", "staging", "temp")]
    for root in roots:
        root.mkdir(exist_ok=True)
    capability = SmartBiCliCapabilityProfile(
        1,
        "smartbi-native-query-v1",
        "business-view-query-v1",
        "native-ok-data-meta-v1",
        "explicit-limit-zero-v1",
        "exact-card-order2-header-detect-v1",
        "cli-existing-encrypted-profile-v1",
    )
    capability_path = tmp_path / "capability.json"
    capability_path.write_bytes(capability.canonical_bytes())
    return SmartBiSettings(
        executable=tmp_path / "smartbiaic.exe",
        raw_root=roots[0],
        staging_root=roots[1],
        temp_root=roots[2],
        node_id="node-01",
        timeout_seconds=30,
        max_attempts=attempts,
        lease_seconds=60,
        approved_tool_version="1.0.0",
        tool_expires_at=NOW + timedelta(days=30),
        credential_expires_at=NOW + timedelta(days=1),
        executable_sha256="a" * 64,
        capability_profile_path=capability_path,
        capability_profile_sha256=capability.sha256,
        account_key="synthetic-account",
        profile_root=tmp_path / "profile",
    )


def _success(rows: int = 1) -> NormalizedExtractionResult:
    capability = SmartBiCliCapabilityProfile(
        1,
        "smartbi-native-query-v1",
        "business-view-query-v1",
        "native-ok-data-meta-v1",
        "explicit-limit-zero-v1",
        "exact-card-order2-header-detect-v1",
        "cli-existing-encrypted-profile-v1",
    )
    return NormalizedExtractionResult(
        _request().batch_identity,
        rows,
        rows,
        SmartBiArtifactEvidence("a" * 64, "future-2099", capability.profile_id, capability.sha256),
        NOW + timedelta(days=30),
        NOW + timedelta(days=1),
    )


class Evidence:
    source_encoding = "utf-8"

    def validate_source_unit(self, _batch) -> None:
        pass

    def __init__(self, events: list[str], parsed_rows: int) -> None:
        self.events = events
        self.parsed_rows = parsed_rows
        self.closed = False

    def __enter__(self) -> Evidence:
        return self

    def __exit__(self, *_args: object) -> None:
        self.closed = True
        self.events.extend(("source.close", "canonical.close"))

    def copy_source_snapshot_to(self, _destination: Path) -> object:
        self.events.append("source.copy")
        return object()

    def copy_canonical_to(self, _destination: Path) -> object:
        self.events.append("canonical.copy")
        return object()


class Published:
    relative_directory = "card_order2.v1/inst-001/2026-09-23/run-001"

    def __init__(self, raw_row_count: int = 2) -> None:
        self.manifest = type(
            "Manifest",
            (),
            {"data_file_sha256": "a" * 64, "raw_row_count": raw_row_count},
        )()


class FakeLedger:
    def __init__(self, events: list[str], recovery: RecoveryAction | None = None) -> None:
        self.events = events
        self.recovery = recovery
        self.acquire_count = 0
        self.recorded: list[tuple[int, str, str | None]] = []
        self.recorded_outcomes: list[Any] = []
        self.confirm_error: Exception | None = None
        self.confirmed_packages: list[PackageEvidence] = []
        self.renew_count = 0
        self.lose_on_renew: int | None = None

    def recover_unit(self, *_args: object, **_kwargs: object) -> RecoveryAction:
        self.events.append("recover")
        if self.recovery is None:
            return RecoveryAction.NO_RECOVERY_EVIDENCE
        return self.recovery

    def acquire_unit(
        self, identity: UnitIdentity, owner: str, duration: timedelta, now: datetime
    ) -> Lease | None:
        self.events.append("lease")
        self.acquire_count += 1
        return Lease(1, identity, owner, self.acquire_count, now + duration)

    def run_source(self, lease: Lease, run_id: str, now: datetime, runner: Any) -> object:
        durable_id = getattr(run_id, "durable_id", run_id)
        self.events.append(f"attempt:{durable_id}")
        return runner(100 + self.acquire_count)

    def renew_unit(self, lease: Lease, duration: timedelta, now: datetime) -> Lease:
        self.events.append("fence")
        self.renew_count += 1
        if self.lose_on_renew == self.renew_count:
            raise LeaseLostError()
        return Lease(
            lease.unit_id, lease.identity, lease.owner, lease.fencing_token, now + duration
        )

    def record_attempt(self, lease: Lease, attempt_id: int, outcome: Any, now: datetime) -> None:
        self.events.append(f"record:{outcome.status}")
        self.recorded.append((attempt_id, outcome.status, outcome.safe_error_code))
        self.recorded_outcomes.append(outcome)

    def mark_source_effect_active(self, _lease: Lease, _attempt_id: int, _now: datetime) -> int:
        self.events.append("effect.active")
        return 1

    @contextmanager
    def source_launch_guard(self, _lease, _attempt_id, generation, _clock):
        assert generation == 1
        yield

    def mark_source_effect_unknown(self, _lease: Lease, _attempt_id: int, _now: datetime) -> None:
        self.events.append("effect.unknown")

    def mark_source_effect_stopped(self, _lease: Lease, _attempt_id: int, _now: datetime) -> None:
        self.events.append("effect.stopped")

    def record_publication_evidence(
        self, _lease: Lease, _attempt_id: int, _now: datetime, **_evidence: object
    ) -> None:
        return None

    def reserve_publication_candidate(
        self, _lease: Lease, _attempt_id: int, reservation: object, _now: datetime
    ) -> None:
        self.events.append(f"reserve:{getattr(reservation, 'candidate_name')}")

    def confirm_package(
        self, lease: Lease, attempt_id: int, package: PackageEvidence, now: datetime
    ) -> None:
        self.events.append("confirm")
        if self.confirm_error is not None:
            raise self.confirm_error
        self.confirmed_packages.append(package)


class FakeRetry:
    max_attempts = 2

    def __init__(self, events: list[str], *, completes: bool = True) -> None:
        self.events = events
        self.completes = completes

    def wait(self, retry_number: int, cancelled: Any) -> bool:
        self.events.append(f"backoff:{retry_number}")
        return self.completes and not cancelled()


def _extractor(
    tmp_path: Path,
    events: list[str],
    *,
    ledger: FakeLedger | None = None,
    parsed: list[NormalizedExtractionResult | SafeExtractionFailure] | None = None,
    retry: Any | None = None,
    cancelled: Any = lambda: False,
    publish_error: PackageError | None = None,
    conversion_error: CsvConversionError | None = None,
    after_run: Any = lambda: None,
    preflight_orphan: PackageOrphanIdentity | None = None,
) -> tuple[SmartBiCliExtractor, FakeLedger, list[Evidence]]:
    selected_ledger = ledger or FakeLedger(events)
    outcomes = list(parsed or [_success()])
    parsed_rows = 0
    evidences: list[Evidence] = []

    class Binding:
        mode = SmartBiProfileMode.MANAGED_SERVICE
        account_key = "synthetic-account"
        profile_root = tmp_path / "profile"
        preflight = True

        def assert_identity(self):
            pass

        @contextmanager
        def hold(self):
            if self.preflight:
                self.preflight = False
                yield tmp_path
            else:
                events.append("profile.open")
                try:
                    yield tmp_path
                finally:
                    events.append("profile.close")

    class Inspector:
        def inspect(self):
            return _success().artifact

    @contextmanager
    def workspace(_root: Path) -> Iterator[Path]:
        events.append("workspace.open")
        try:
            (tmp_path / "staging" / "attempt").mkdir(exist_ok=True)
            (tmp_path / "staging" / "attempt" / "source.csv").unlink(missing_ok=True)
            yield tmp_path / "staging" / "attempt"
        finally:
            events.append("workspace.close")

    def command(*_args: object) -> object:
        events.append("command")
        return object()

    class Runner:
        def run(self, _command: object, _timeout: float, *, launch_guard) -> object:
            with launch_guard():
                pass
            events.append("run")
            try:
                after_run()
                return object()
            finally:
                events.append("runner.cleanup")

    def parse(_outcome: object, _batch: BatchIdentity, _output: Path, **_kwargs) -> Any:
        nonlocal parsed_rows
        events.append("parse")
        selected = outcomes.pop(0)
        if isinstance(selected, NormalizedExtractionResult):
            parsed_rows = selected.returned_rows
        return selected

    def convert(*_args: object, **_kwargs: object) -> Evidence:
        events.append("convert")
        if conversion_error is not None:
            raise conversion_error
        evidence = Evidence(events, parsed_rows)
        evidences.append(evidence)
        return evidence

    class Publisher:
        def inspect_candidate(self, *_args: object, **_kwargs: object) -> object:
            if preflight_orphan is not None:
                reserver = _kwargs.get("candidate_reserver")
                if callable(reserver):
                    reserver(preflight_orphan.candidate_name)
            return preflight_orphan

        def publish(
            self,
            _request: object,
            outcome: Any,
            evidence: Evidence,
            *_args: object,
            **_kwargs: object,
        ) -> Published:
            if publish_error is not None:
                raise publish_error
            if (
                outcome.returned_rows != outcome.total_rows
                or outcome.returned_rows != evidence.parsed_rows
            ):
                raise PackageError(PackageErrorCode.INVALID_INPUT)
            candidate_reserver = _kwargs.get("candidate_reserver")
            if callable(candidate_reserver):
                candidate_reserver("run-001.partial")
            candidate_observer = _kwargs.get("candidate_observer")
            if callable(candidate_observer):
                candidate_observer(PackageOrphanIdentity("run-001.partial", 7, 9))
            evidence.copy_source_snapshot_to(tmp_path / "source-copy")
            evidence.copy_canonical_to(tmp_path / "canonical-copy")
            atomic_observer = _kwargs.get("atomic_candidate_observer")
            published = Published(outcome.returned_rows)
            if callable(atomic_observer):
                atomic_observer(published)
            events.append("publish")
            return published

    def verify(relative: str) -> PackageEvidence:
        events.append("verify")
        return PackageEvidence(
            relative,
            "a" * 64,
            NOW,
            parsed_rows,
            parsed_rows,
            parsed_rows,
            parsed_rows,
        )

    extractor = SmartBiCliExtractor(
        settings=_settings(tmp_path),
        profile_binding=Binding(),
        artifact_inspector=Inspector(),
        ledger=selected_ledger,
        publisher=Publisher(),
        package_verifier=verify,
        retry_policy=retry or FakeRetry(events),
        clock=lambda: NOW,
        workspace_factory=workspace,
        command_builder=command,
        runner_factory=lambda _home: Runner(),
        result_parser=parse,
        converter=convert,
        cancellation_requested=cancelled,
    )
    return extractor, selected_ledger, evidences


def test_existing_candidate_is_bound_before_credentials_or_runner(tmp_path: Path) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(
        tmp_path,
        events,
        preflight_orphan=PackageOrphanIdentity("run-001.partial", 7, 9),
    )

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "PUBLICATION_INDETERMINATE"
    assert "profile.open" not in events
    assert "run" not in events
    assert ledger.recorded_outcomes[-1].orphan == OrphanIdentity("run-001.partial", 7, 9)


@pytest.mark.parametrize("rows", [0, 2])
def test_extract_runs_one_way_sequence_and_closes_resources(tmp_path: Path, rows: int) -> None:
    events: list[str] = []
    extractor, ledger, evidences = _extractor(tmp_path, events, parsed=[_success(rows)])

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.PACKAGED, events
    assert result.raw_row_count == rows
    assert result.package_directory == Published.relative_directory
    assert result.attempts_used == 1
    assert ledger.confirmed_packages[-1] == PackageEvidence(
        Published.relative_directory, "a" * 64, NOW, rows, rows, rows, rows
    )
    assert events == [
        "recover",
        "lease",
        f"attempt:{_attempt_identity(_request(), 1)}",
        "fence",
        "fence",
        "workspace.open",
        "fence",
        "profile.open",
        "command",
        "fence",
        "effect.active",
        "run",
        "runner.cleanup",
        "effect.stopped",
        "fence",
        "parse",
        "fence",
        "convert",
        "fence",
        "fence",
        "reserve:run-001.partial",
        "fence",
        "fence",
        "fence",
        "fence",
        "source.copy",
        "fence",
        "canonical.copy",
        "fence",
        "fence",
        "publish",
        "source.close",
        "canonical.close",
        "profile.close",
        "workspace.close",
        "fence",
        "verify",
        "fence",
        "confirm",
        "fence",
    ]
    assert evidences[0].closed
    assert events.index("runner.cleanup") < events.index("convert")
    assert events.index("source.close") < events.index("canonical.close")


def test_retryable_failure_releases_resources_and_reacquires_fence(tmp_path: Path) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(
        tmp_path,
        events,
        parsed=[SafeExtractionFailure("SMARTBI_CONNECTION_RESET", True), _success()],
    )

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.PACKAGED
    assert result.attempts_used == 2
    assert ledger.acquire_count == 2
    assert [item[1:] for item in ledger.recorded] == [
        ("failed", "SMARTBI_CONNECTION_RESET"),
    ]
    assert events.count("run") == 2
    assert events.index("profile.close") < events.index("backoff:1")
    assert events.index("backoff:1") < events.index("lease", events.index("lease") + 1)


def test_terminal_failure_does_not_retry_and_is_safe(tmp_path: Path) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(
        tmp_path,
        events,
        parsed=[SafeExtractionFailure("SMARTBI_AUTHENTICATION_FAILED", False)],
    )

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "SMARTBI_AUTHENTICATION_FAILED"
    assert result.attempts_used == 1
    assert ledger.acquire_count == 1
    assert events.count("run") == 1
    assert "backoff:1" not in events


@pytest.mark.parametrize(
    ("tool_expiry", "credential_expiry", "code"),
    [
        (NOW, NOW + timedelta(days=1), "SMARTBI_TOOL_EXPIRED"),
        (NOW + timedelta(days=1), NOW, "SMARTBI_CREDENTIAL_EXPIRED"),
    ],
)
def test_authoritative_health_gate_fails_before_source_attempt(
    tmp_path: Path, tool_expiry: datetime, credential_expiry: datetime, code: str
) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(tmp_path, events)
    object.__setattr__(extractor._settings, "tool_expires_at", tool_expiry)
    object.__setattr__(extractor._settings, "credential_expires_at", credential_expiry)

    result = extractor.extract(_request())

    assert result.safe_error_code == code
    assert events == ["recover"]
    assert ledger.acquire_count == 0


def test_result_health_must_match_authoritative_prequery_evidence(tmp_path: Path) -> None:
    events: list[str] = []
    mismatched = replace(_success(), tool_expires_at=NOW + timedelta(days=29))
    extractor, _ledger, _evidence = _extractor(tmp_path, events, parsed=[mismatched])

    result = extractor.extract(_request())

    assert result.safe_error_code == "SMARTBI_HEALTH_EVIDENCE_MISMATCH"
    assert "convert" not in events


@pytest.mark.parametrize(
    "recovery",
    [
        RecoveryAction.PACKAGE_CONFIRMED,
        RecoveryAction.ALREADY_CONFIRMED,
        RecoveryAction.ALREADY_ACKNOWLEDGED,
    ],
)
def test_durable_recovery_never_invokes_source(tmp_path: Path, recovery: RecoveryAction) -> None:
    events: list[str] = []
    ledger = FakeLedger(events, recovery)
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.EXTRACTED
    assert result.raw_row_count == 0
    assert result.attempts_used is None
    assert result.recovery_action == recovery.value
    assert events == ["recover"]


def test_competing_worker_and_lease_loss_never_blindly_run_or_retry(tmp_path: Path) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    ledger.acquire_unit = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "SMARTBI_LEASE_UNAVAILABLE"
    assert events == ["recover"]

    events.clear()
    ledger = FakeLedger(events)
    ledger.run_source = lambda *_args, **_kwargs: (_ for _ in ()).throw(LeaseLostError())  # type: ignore[method-assign]
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)
    result = extractor.extract(_request())
    assert result.safe_error_code == "SMARTBI_LEASE_LOST"
    assert events.count("run") == 0


def test_cancellation_interrupts_backoff_and_records_safe_terminal_evidence(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    retry = FakeRetry(events, completes=False)
    extractor, ledger, _evidence = _extractor(
        tmp_path,
        events,
        parsed=[SafeExtractionFailure("SMARTBI_TIMEOUT", True)],
        retry=retry,
    )

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "SMARTBI_CANCELLED"
    assert events.count("run") == 1
    assert [item[1:] for item in ledger.recorded[-2:]] == [
        ("failed", "SMARTBI_TIMEOUT"),
        ("failed", "SMARTBI_CANCELLED"),
    ]


def test_indeterminate_publication_is_recorded_with_orphan_and_never_retried(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    error = PackageError(
        PackageErrorCode.PUBLICATION_INDETERMINATE,
        orphan=PackageOrphanIdentity("run-001.partial", 7, 9),
    )
    extractor, ledger, _evidence = _extractor(tmp_path, events, publish_error=error)

    result = extractor.extract(_request())

    assert result.safe_error_code == "PUBLICATION_INDETERMINATE"
    assert events.count("run") == 1
    assert "backoff:1" not in events
    assert ledger.recorded[-1][1:] == ("failed", "PUBLICATION_INDETERMINATE")
    assert ledger.recorded_outcomes[-1].orphan == OrphanIdentity("run-001.partial", 7, 9)


def test_post_rename_indeterminate_records_final_candidate_before_return(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    error = PackageError(
        PackageErrorCode.PUBLICATION_INDETERMINATE,
        orphan=PackageOrphanIdentity("run-001.partial", 7, 9),
        package_candidate=Published(),  # type: ignore[arg-type]
    )
    extractor, ledger, _evidence = _extractor(tmp_path, events, publish_error=error)

    result = extractor.extract(_request())

    assert result.safe_error_code == "PUBLICATION_INDETERMINATE"
    assert events.count("run") == 1
    outcome = ledger.recorded_outcomes[-1]
    assert outcome.status == "extracted"
    assert outcome.package == PackageEvidence(
        Published.relative_directory, "a" * 64, NOW, 2, 2, 2, 2
    )
    assert outcome.orphan == OrphanIdentity("run-001.partial", 7, 9)


def test_unresolved_orphan_recovery_action_has_zero_source_calls(tmp_path: Path) -> None:
    events: list[str] = []
    ledger = FakeLedger(events, RecoveryAction.RECOVERY_REQUIRED)
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)

    result = extractor.extract(_request())

    assert result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert events == ["recover"]


def test_unknown_confirmation_outcome_returns_recovery_required_without_source_rerun(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    ledger.confirm_error = SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert events.count("run") == 1
    assert "backoff:1" not in events


def test_bounded_retry_policy_uses_injected_waiter_without_sleep() -> None:
    calls: list[float] = []
    policy = BoundedRetryPolicy(
        3, (0.25, 0.5), lambda delay, _cancelled: calls.append(delay) or True
    )

    assert policy.wait(1, lambda: False)
    assert policy.wait(2, lambda: False)
    assert calls == [0.25, 0.5]


def test_stale_fence_after_runner_prevents_conversion_publication_confirmation_and_success(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    ledger.lose_on_renew = 5
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "SMARTBI_LEASE_LOST"
    assert events.count("run") == 1
    assert "convert" not in events
    assert "publish" not in events
    assert "confirm" not in events


def test_source_effect_is_durable_active_before_run_and_stopped_before_parse(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    extractor, _ledger, _evidence = _extractor(tmp_path, events)

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.PACKAGED
    assert events.index("effect.active") < events.index("run")
    assert events.index("run") < events.index("effect.stopped") < events.index("parse")


def test_unconfirmed_runner_termination_leaves_unknown_effect_and_safe_recovery_required(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    def termination_unknown() -> None:
        raise RuntimeError("p" + "assword=DO-NOT-LEAK C:\\private")

    extractor, _ledger, _evidence = _extractor(tmp_path, events, after_run=termination_unknown)

    result = extractor.extract(_request())

    assert result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert events.index("effect.active") < events.index("run") < events.index("effect.unknown")
    assert "effect.stopped" not in events
    assert "parse" not in events
    assert "DO-NOT-LEAK" not in repr(result)


def test_inflight_heartbeat_renews_lease_while_source_effect_is_running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)
    original_heartbeat = service_module._lease_heartbeat
    monkeypatch.setattr(
        service_module,
        "_lease_heartbeat",
        lambda renew, lost, *, interval_seconds: original_heartbeat(
            renew, lost, interval_seconds=0.05
        ),
    )
    monotonic_start = time.monotonic()
    extractor._clock = lambda: NOW + timedelta(seconds=time.monotonic() - monotonic_start)
    renewed_during_run = False

    class SlowRunner:
        def run(self, _command: object, _timeout: float, *, launch_guard) -> object:
            with launch_guard():
                pass
            nonlocal renewed_during_run
            events.append("run")
            before = ledger.renew_count
            time.sleep(1.2)
            renewed_during_run = ledger.renew_count > before
            return object()

    extractor._runner_factory = lambda _home: SlowRunner()
    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.PACKAGED
    assert renewed_during_run


def test_heartbeat_loss_cancels_and_fails_closed_before_result_parsing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)
    original_heartbeat = service_module._lease_heartbeat
    monkeypatch.setattr(
        service_module,
        "_lease_heartbeat",
        lambda renew, lost, *, interval_seconds: original_heartbeat(
            renew, lost, interval_seconds=0.05
        ),
    )
    monotonic_start = time.monotonic()
    extractor._clock = lambda: NOW + timedelta(seconds=time.monotonic() - monotonic_start)

    class SlowRunner:
        def run(self, _command: object, _timeout: float, *, launch_guard) -> object:
            with launch_guard():
                pass
            events.append("run")
            ledger.lose_on_renew = ledger.renew_count + 1
            time.sleep(0.7)
            return object()

    extractor._runner_factory = lambda _home: SlowRunner()
    result = extractor.extract(_request())

    assert result.safe_error_code == "SMARTBI_LEASE_LOST"
    assert "parse" not in events
    assert "publish" not in events


def test_unexpected_secret_bearing_heartbeat_error_fails_closed_and_joins(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)
    original_heartbeat = service_module._lease_heartbeat
    monkeypatch.setattr(
        service_module,
        "_lease_heartbeat",
        lambda renew, lost, *, interval_seconds: original_heartbeat(
            renew, lost, interval_seconds=0.05
        ),
    )
    monotonic_start = time.monotonic()
    extractor._clock = lambda: NOW + timedelta(seconds=time.monotonic() - monotonic_start)
    original_renew = ledger.renew_unit

    def explode(lease: Lease, duration: timedelta, now: datetime) -> Lease:
        if events.count("run"):
            raise RuntimeError("p" + "assword=DO-NOT-LEAK C:\\private")
        return original_renew(lease, duration, now)

    ledger.renew_unit = explode  # type: ignore[method-assign]

    class SlowRunner:
        def run(self, _command: object, _timeout: float, *, launch_guard) -> object:
            with launch_guard():
                pass
            events.append("run")
            time.sleep(0.7)
            return object()

    extractor._runner_factory = lambda _home: SlowRunner()
    result = extractor.extract(_request())

    assert result.safe_error_code == "SMARTBI_LEASE_LOST"
    assert "parse" not in events
    assert "publish" not in events
    assert "confirm" not in events
    assert "DO-NOT-LEAK" not in repr(result)
    assert not any(thread.name == "cardbi-smartbi-lease" for thread in threading.enumerate())


def test_heartbeat_exception_forces_old_source_exit_before_competing_reacquisition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)
    original_heartbeat = service_module._lease_heartbeat
    monkeypatch.setattr(
        service_module,
        "_lease_heartbeat",
        lambda renew, lost, *, interval_seconds: original_heartbeat(
            renew, lost, interval_seconds=0.01
        ),
    )
    process_alive = threading.Event()
    process_gone = threading.Event()
    heartbeat_failed = threading.Event()
    competitor_checked = threading.Event()
    global_invocations = 0
    invocation_snapshots: list[int] = []
    competing_results: list[str] = []
    original_renew = ledger.renew_unit

    def explode_near_timeout(lease: Lease, duration: timedelta, now: datetime) -> Lease:
        if process_alive.is_set():
            heartbeat_failed.set()
            raise RuntimeError("p" + "assword=DO-NOT-LEAK C:\\private")
        return original_renew(lease, duration, now)

    ledger.renew_unit = explode_near_timeout  # type: ignore[method-assign]

    class ForceOnlyRunner:
        def run(self, _command: object, _timeout: float, *, launch_guard) -> object:
            with launch_guard():
                pass
            nonlocal global_invocations
            global_invocations += 1
            events.append("run")
            process_alive.set()
            assert heartbeat_failed.wait(1)
            assert competitor_checked.wait(1)
            while not extractor._force_effect_termination():
                time.sleep(0.001)
            events.append("force-tree")
            process_alive.clear()
            process_gone.set()
            return object()

    extractor._runner_factory = lambda _home: ForceOnlyRunner()

    def compete() -> None:
        nonlocal global_invocations
        assert process_alive.wait(1)
        assert heartbeat_failed.wait(1)
        competing_results.append("denied" if process_alive.is_set() else "premature")
        invocation_snapshots.append(global_invocations)
        competitor_checked.set()
        assert process_gone.wait(1)
        competing_results.append("acquired")
        invocation_snapshots.append(global_invocations)
        global_invocations += 1

    competitor = threading.Thread(target=compete, name="competing-worker")
    competitor.start()
    result = extractor.extract(_request())
    competitor.join(1)

    assert not competitor.is_alive()
    assert result.safe_error_code == "SMARTBI_LEASE_LOST"
    assert competing_results == ["denied", "acquired"]
    assert invocation_snapshots == [1, 1]
    assert events.index("force-tree") < events.index("profile.close")
    assert global_invocations == 2
    assert "parse" not in events
    assert "publish" not in events
    assert "confirm" not in events
    assert "DO-NOT-LEAK" not in repr(result)


def test_cancellation_after_runner_prevents_conversion_publication_and_success(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    cancelled = False

    def cancel_after_run() -> None:
        nonlocal cancelled
        cancelled = True

    extractor, ledger, _evidence = _extractor(
        tmp_path,
        events,
        cancelled=lambda: cancelled,
        after_run=cancel_after_run,
    )

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "SMARTBI_CANCELLED"
    assert "convert" not in events
    assert "publish" not in events
    assert "confirm" not in events
    assert ledger.recorded[-1][1:] == ("failed", "SMARTBI_CANCELLED")


def test_stale_fence_during_retained_copy_prevents_copy_and_publication(tmp_path: Path) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    ledger.lose_on_renew = 7
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)

    result = extractor.extract(_request())

    assert result.safe_error_code == "SMARTBI_LEASE_LOST"
    assert "convert" in events
    assert "source.copy" not in events
    assert "canonical.copy" not in events
    assert "publish" not in events


def test_stale_fence_before_confirmation_cannot_confirm_or_succeed(tmp_path: Path) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)
    ledger.lose_on_renew = 17
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert "publish" in events
    assert "verify" in events
    assert "confirm" not in events


def test_cancellation_after_confirmation_cannot_return_success(tmp_path: Path) -> None:
    events: list[str] = []
    cancelled = False
    ledger = FakeLedger(events)
    original_confirm = ledger.confirm_package

    def confirm_then_cancel(*args: Any, **kwargs: Any) -> None:
        nonlocal cancelled
        original_confirm(*args, **kwargs)
        cancelled = True

    ledger.confirm_package = confirm_then_cancel  # type: ignore[method-assign]
    extractor, _ledger, _evidence = _extractor(
        tmp_path, events, ledger=ledger, cancelled=lambda: cancelled
    )

    result = extractor.extract(_request())

    assert result.status is ExtractionStatus.FAILED
    assert result.safe_error_code == "SMARTBI_CANCELLED"
    assert events.count("confirm") == 1


def test_csv_indeterminate_orphan_is_persisted_exactly(tmp_path: Path) -> None:
    events: list[str] = []
    orphan = StagingOrphanIdentity(".cardbi-copy-0123456789abcdef", 17, 23)
    error = CsvConversionError(CsvConversionErrorCode.PUBLICATION_INDETERMINATE, orphan=orphan)
    extractor, ledger, _evidence = _extractor(tmp_path, events, conversion_error=error)

    result = extractor.extract(_request())

    assert result.safe_error_code == "PUBLICATION_INDETERMINATE"
    persisted = ledger.recorded_outcomes[-1].orphan
    assert persisted is not None
    assert persisted.candidate_name == ".cardbi-copy-0123456789abcdef"
    assert persisted.kind.value == "retained_copy_file"
    assert persisted.location.value == "managed_staging"


@pytest.mark.parametrize(
    "terminal_code",
    [
        "SMARTBI_AUTHENTICATION_FAILED",
        "SMARTBI_PERMISSION_DENIED",
        "SMARTBI_SCHEMA_ERROR",
        "SMARTBI_ROW_COUNT_MISMATCH",
        "SMARTBI_RESULT_ENCODING_INVALID",
        "SMARTBI_UNCLASSIFIED_FAILURE",
        "SMARTBI_CLEANUP_FAILED",
    ],
)
def test_terminal_code_never_retries_even_with_contradictory_true_flag(
    tmp_path: Path, terminal_code: str
) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(
        tmp_path,
        events,
        parsed=[SafeExtractionFailure(terminal_code, True), _success()],
    )

    result = extractor.extract(_request())

    assert result.safe_error_code == terminal_code
    assert ledger.acquire_count == 1
    assert events.count("run") == 1


def test_attempt_identity_includes_public_attempt_and_retry_ordinal(tmp_path: Path) -> None:
    events: list[str] = []
    extractor, _ledger, _evidence = _extractor(
        tmp_path,
        events,
        parsed=[SafeExtractionFailure("SMARTBI_TIMEOUT", True), _success()],
    )

    result = extractor.extract(_request(rows_attempt=7))

    assert result.status is ExtractionStatus.PACKAGED
    attempt_events = [event for event in events if event.startswith("attempt:sbi2-")]
    assert len(attempt_events) == 2
    assert len(set(attempt_events)) == 2


def test_attempt_identity_is_fixed_width_hash_backed_and_kind_separated() -> None:
    from cardbi.connector.smartbi.service import _attempt_identity

    request = _request(rows_attempt=2_147_483_647)
    long_request = ExtractionRequest(
        request.batch_identity,
        "r" * 64,
        request.attempt,
        request.source_parameters,
    )

    source = _attempt_identity(long_request, 6)
    cancelled = _attempt_identity(long_request, 6, cancellation=True)

    assert len(source) <= 64
    assert len(cancelled) <= 64
    assert source != cancelled
    assert long_request.run_id not in source
    assert source == _attempt_identity(long_request, 6)


def test_cancellation_during_backoff_appends_cancelled_evidence(tmp_path: Path) -> None:
    events: list[str] = []
    retry = FakeRetry(events, completes=False)
    extractor, ledger, _evidence = _extractor(
        tmp_path,
        events,
        parsed=[SafeExtractionFailure("SMARTBI_TIMEOUT", True)],
        retry=retry,
    )

    result = extractor.extract(_request(rows_attempt=4))

    assert result.safe_error_code == "SMARTBI_CANCELLED"
    assert ledger.recorded[-2:] == [
        (101, "failed", "SMARTBI_TIMEOUT"),
        (102, "failed", "SMARTBI_CANCELLED"),
    ]
    assert len([event for event in events if event.startswith("attempt:sbi2-")]) == 2


def test_bounded_retry_policy_rejects_unused_delays() -> None:
    with pytest.raises(ValueError, match="exactly"):
        BoundedRetryPolicy(2, (0.1, 0.2))


def test_realistic_parsed_count_mismatch_fails_before_package_confirmation(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    extractor, _ledger, _evidence = _extractor(tmp_path, events, parsed=[_success(2)])

    def mismatching_converter(*_args: object, **_kwargs: object) -> Evidence:
        events.append("convert")
        return Evidence(events, 1)

    extractor._converter = mismatching_converter  # type: ignore[attr-defined]
    result = extractor.extract(_request())

    assert result.safe_error_code == "INVALID_INPUT"
    assert "confirm" not in events


def test_repeated_identical_invocation_is_no_source_but_later_public_attempt_is_unique(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    class StatefulLedger(FakeLedger):
        def __init__(self, selected_events: list[str]) -> None:
            super().__init__(selected_events)
            self.run_ids: set[str] = set()

        def run_source(self, lease: Lease, run_id: str, now: datetime, runner: Any) -> object:
            durable_id = str(getattr(run_id, "durable_id", run_id))
            self.events.append(f"attempt:{durable_id}")
            if durable_id in self.run_ids:
                raise LeaseLostError()
            self.run_ids.add(durable_id)
            return runner(100 + len(self.run_ids))

    ledger = StatefulLedger(events)
    extractor, _ledger, _evidence = _extractor(
        tmp_path,
        events,
        ledger=ledger,
        parsed=[
            SafeExtractionFailure("SMARTBI_AUTHENTICATION_FAILED", False),
            _success(),
        ],
    )

    first = extractor.extract(_request(rows_attempt=1))
    repeated = extractor.extract(_request(rows_attempt=1))
    later = extractor.extract(_request(rows_attempt=2))

    assert first.safe_error_code == "SMARTBI_AUTHENTICATION_FAILED"
    assert repeated.safe_error_code == "SMARTBI_LEASE_LOST"
    assert later.status is ExtractionStatus.PACKAGED
    assert events.count("run") == 2
    assert len(ledger.run_ids) == 2
    assert all(value.startswith("sbi2-") and len(value) <= 64 for value in ledger.run_ids)


def test_preflight_unknown_commit_has_exactly_zero_external_side_effects(tmp_path: Path) -> None:
    events: list[str] = []
    ledger = FakeLedger(events)

    def unknown(*_args: object, **_kwargs: object) -> RecoveryAction:
        events.append("recover")
        raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)

    ledger.recover_unit = unknown  # type: ignore[method-assign]
    extractor, _ledger, _evidence = _extractor(tmp_path, events, ledger=ledger)

    result = extractor.extract(_request())

    assert result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert events == ["recover"]


def test_contaminated_boundary_exception_is_translated_without_leaking_details(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    secret = SYNTHETIC_CREDENTIAL
    extractor, _ledger, _evidence = _extractor(tmp_path, events)

    def contaminated_parser(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(secret)

    extractor._result_parser = contaminated_parser  # type: ignore[attr-defined]
    result = extractor.extract(_request())
    rendered = repr(result) + repr(asdict(result))

    assert result.safe_error_code == "SMARTBI_INTERNAL_FAILURE"
    assert secret not in rendered
    for fragment in ("top-secret", "C:\\private", "--token", "stdout", "stderr"):
        assert fragment not in rendered


@pytest.mark.parametrize("control", ["institution_id", "start_date", "end_date"])
def test_command_parameter_mismatch_records_campaign_wide_failure_before_launch(
    tmp_path: Path, control: str
) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(tmp_path, events)
    extractor._command_builder = build_card_order2_managed_command
    request = _request()
    request = ExtractionRequest(
        request.batch_identity,
        request.run_id,
        request.attempt,
        {**request.source_parameters, control: "wrong-scope"},
    )

    result = extractor.extract(request)

    assert result.safe_error_code == "SMARTBI_BATCH_MISMATCH"
    assert ledger.recorded == [(101, "failed", "SMARTBI_BATCH_MISMATCH")]
    assert "run" not in events and "effect.active" not in events
    assert not any(event.startswith("backoff:") for event in events)


@pytest.mark.parametrize("boundary", ["command", "parser", "workspace"])
def test_non_parameter_boundary_errors_keep_internal_failure(tmp_path: Path, boundary: str) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(tmp_path, events)
    secret = SYNTHETIC_CREDENTIAL_2

    def fail(*_args: object, **_kwargs: object) -> object:
        if boundary == "command":
            raise RuntimeError(secret)
        raise ValueError(secret)

    if boundary == "command":
        extractor._command_builder = fail  # type: ignore[assignment]
    elif boundary == "parser":
        extractor._result_parser = fail
    else:
        extractor._workspace_factory = fail  # type: ignore[assignment]

    result = extractor.extract(_request())

    assert result.safe_error_code == "SMARTBI_INTERNAL_FAILURE"
    assert ledger.recorded == [(101, "failed", "SMARTBI_INTERNAL_FAILURE")]
    assert secret not in repr(result) + repr(ledger.recorded_outcomes)


def test_production_operational_events_use_authoritative_facts_and_emit_required_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(tmp_path, events)
    ledger.operational_facts = lambda _identity: OperationalFacts(  # type: ignore[attr-defined]
        NOW - timedelta(hours=40), None, 3
    )
    monkeypatch.setattr(
        "cardbi.connector.smartbi.service.shutil.disk_usage",
        lambda _path: type("Usage", (), {"free": 5, "total": 100})(),
    )
    request = ExtractionRequest(
        _request().batch_identity,
        "01K6F1P2Q3R4S5T6V7W8X9Y0ZA",
        1,
        _request().source_parameters,
    )
    result = extractor._failed(NOW, "SMARTBI_SCHEMA_ERROR", 1)

    extraction_event, health_event = extractor.operational_events(request, result)

    assert extraction_event["event"] == "SMARTBI_EXTRACTION"
    assert extraction_event["safe_error_code"] == "SOURCE_SCHEMA_MISMATCH"
    assert health_event["event"] == "SMARTBI_HEALTH"
    assert set(health_event["alert_codes"]) >= {
        "SOURCE_SCHEMA_MISMATCH",
        "MISSING_LAST_SUCCESS",
        "CHECKPOINT_STALE",
        "DISK_LOW",
        "REPEATED_TRANSIENT_FAILURE",
    }
    rendered = repr((extraction_event, health_event))
    assert str(tmp_path) not in rendered
    assert "password" not in rendered.casefold()


def test_production_operational_events_hash_non_slug_institution_identifier(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    extractor, ledger, _evidence = _extractor(tmp_path, events)
    ledger.operational_facts = lambda _identity: OperationalFacts(None, None, 0)  # type: ignore[attr-defined]
    original = _request()
    request = ExtractionRequest(
        BatchIdentity(
            original.batch_identity.source_resource_id,
            "INST_001.EXTERNAL",
            original.batch_identity.business_date,
        ),
        "01K6F1P2Q3R4S5T6V7W8X9Y0ZA",
        1,
        original.source_parameters,
    )

    extraction_event, health_event = extractor.operational_events(
        request, extractor._failed(NOW, "SMARTBI_TIMEOUT", 1)
    )

    assert extraction_event["institution_alias"].startswith("institution.")
    assert extraction_event["institution_alias"] == health_event["institution_alias"]
    assert "INST_001.EXTERNAL" not in extraction_event["institution_alias"]
