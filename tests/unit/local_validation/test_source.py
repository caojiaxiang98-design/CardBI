"""Source assembly with actual synthetic Python children and typed synthetic ACL facts."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import ctypes
from ctypes import wintypes
import hashlib
import importlib
import importlib.util
import os
import pickle
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from cardbi.connector.smartbi.command import SmartBiCommand
from cardbi.contracts.report_input import BuildMode
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalErrorCode,
    LocalLaunchKey,
    LocalLaunchKind,
    LocalPolicy,
    LocalReuseKey,
    LocalRunContext,
)
from cardbi.local_validation.process import LocalProcessSupervisor
from cardbi.local_validation.storage import preflight_local
from tests.unit.local_validation.test_storage import abundant_space, safe_facts, synthetic_settings

pytestmark = pytest.mark.skipif(os.name != "nt", reason="actual Windows synthetic source processes")


def api() -> Any:
    assert importlib.util.find_spec("cardbi.local_validation.source") is not None, (
        "local source missing"
    )
    return importlib.import_module("cardbi.local_validation.source")


def protected_facts(path: Path) -> Any:
    return replace(safe_facts(path), protected=True)


class MemoryLedger:
    """Protocol consumer fixture, not SQL evidence. No automatic operation replay."""

    def __init__(self, attempt: LocalAttempt) -> None:
        self.attempt = attempt
        self.reservations = 0
        self.events: list[Any] = []
        self.failure: str | None = None

    def reserve_launch(self, attempt_id: str, owner_token: str) -> LocalAttempt:
        assert attempt_id == self.attempt.attempt_id and owner_token == "synthetic-owner"
        self.reservations += 1
        if self.failure == "reserve":
            raise RuntimeError("private DB acknowledgement")
        if self.attempt.state is LocalAttemptState.PLANNED:
            self.attempt = replace(
                self.attempt,
                state=LocalAttemptState.LAUNCH_RESERVED,
                reserved_at_utc=datetime.now(UTC),
            )
        return self.attempt

    def record_launch(self, attempt_id: str, owner_token: str, event: Any) -> None:
        assert attempt_id == self.attempt.attempt_id and owner_token == "synthetic-owner"
        if self.failure == event.kind.value:
            raise RuntimeError("private DB acknowledgement")
        expected = [LocalLaunchKind.CONTAINED, LocalLaunchKind.RESUMED, LocalLaunchKind.CLEANUP]
        assert event.kind == expected[len(self.events)]
        self.events.append(event)


FAKE = r"""
import json, os, pathlib, subprocess, sys, time
scenario, counter, ready, release = sys.argv[1:5]
args = sys.argv[5:]
counter = pathlib.Path(counter)
counter.write_text(str(int(counter.read_text()) + 1) if counter.exists() else '1')
output = pathlib.Path(args[args.index('--output') + 1])
if scenario == 'descendant':
    child = subprocess.Popen([sys.executable, '-I', '-c', 'import time;time.sleep(10)'])
    pathlib.Path(ready).write_text(str(child.pid))
if scenario == 'timeout':
    pathlib.Path(ready).touch()
    time.sleep(10)
if scenario == 'crash-inspection':
    pathlib.Path(ready).touch()
    until = time.monotonic() + 30
    while not pathlib.Path(release).exists() and time.monotonic() < until:
        time.sleep(.01)
if scenario == 'late':
    pathlib.Path(ready).touch()
    while not pathlib.Path(release).exists(): time.sleep(.005)
output.write_bytes(b'x' * 70000 if scenario == 'archive-chunks' else b'synthetic,original\n')
if scenario == 'missing-response': sys.exit(0)
if scenario == 'flood':
    sys.stdout.write('x' * 100000)
    sys.exit(0)
rows = True if scenario == 'bool' else 1
result = {'ok':True, 'data':{'outputPath':str(output), 'rowCount':rows}, 'meta':{'totalRows':2 if scenario == 'mismatch' else 1}}
result['tool'] = {'version':'arbitrary future 9999.0-preview'}
if scenario == 'expired': result['tool']['expiresAt'] = '2020-01-01T00:00:00Z'
if scenario == 'failed-health': result['credential'] = {'status':'failure'}
print(json.dumps(result))
"""


class NativeFakeSource:
    def __init__(self, root: Path, scenario: str = "success") -> None:
        self.scenario = scenario
        self.script = root / "synthetic_source.py"
        self.script.write_text(FAKE, encoding="utf-8")
        self.counter = root / "source-counter"
        self.ready = root / "source-ready"
        self.release = root / "source-release"
        self.commands: list[SmartBiCommand] = []

    def run(self, command: SmartBiCommand, **kwargs: Any) -> Any:
        self.commands.append(command)
        if self.scenario in ("timeout", "late"):
            # Only tighten the native child's budget; leave time for real preflight
            # and protected evidence writes in the source caller's overall context.
            kwargs["timeout_seconds"] = min(kwargs["timeout_seconds"], 2.0)
        synthetic = SmartBiCommand(
            (
                sys.executable,
                "-I",
                str(self.script),
                self.scenario,
                str(self.counter),
                str(self.ready),
                str(self.release),
                *command.argv[1:],
            ),
            command.safe_identity,
        )
        if self.scenario == "late":
            original_cancel = kwargs["cancellation_requested"]
            timeout = kwargs["timeout_seconds"]
            triggered = False

            def cancel() -> bool:
                nonlocal triggered
                if self.ready.exists() and not triggered:
                    triggered = True
                    self.release.touch()
                    # Child completes with exit0 while this bounded check crosses the deadline.
                    threading.Event().wait(timeout + 0.1)
                return bool(original_cancel())

            kwargs["cancellation_requested"] = cancel
        return LocalProcessSupervisor().run(synthetic, **kwargs)


def setup(root: Path, scenario: str = "success", **callbacks: Any) -> tuple[Any, ...]:
    module = api()
    settings = synthetic_settings(root)
    with Path(sys.executable).open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    settings = replace(
        settings,
        executable=Path(sys.executable),
        executable_sha256=digest,
        policy=LocalPolicy(timeout_seconds=60),
    )
    preflight = preflight_local(settings, acl_reader=protected_facts, free_bytes=abundant_space)
    attempt = LocalAttempt(
        "synthetic-attempt",
        "synthetic-job",
        LocalReuseKey(
            LocalLaunchKey(
                BuildMode.LOCAL_NONFORMAL, "card_order2.v1", "100570000001", date(2026, 9, 1)
            ),
            preflight.binding_generation,
            digest,
            settings.capability_profile_sha256,
            "synthetic-parser",
            "synthetic-dedup",
        ),
        1,
        LocalAttemptState.PLANNED,
        60,
        "synthetic-actor",
        datetime.now(UTC),
    )
    ledger = MemoryLedger(attempt)
    process = NativeFakeSource(root, scenario)
    store = module.LocalSourceArtifactStore(settings, acl_reader=protected_facts)
    runner = module.PersonalLocalSourceRunner(
        settings,
        ledger,
        process_supervisor=process,
        artifact_store=store,
        acl_reader=protected_facts,
        free_bytes=abundant_space,
        cancellation_requested=callbacks.get("cancel", lambda: False),
        lease_valid=callbacks.get("lease", lambda: True),
    )
    context = LocalRunContext(
        "synthetic-owner",
        1,
        "synthetic-correlation",
        datetime.now(UTC) + timedelta(seconds=20),
        settings.policy,
    )
    return runner, attempt, context, ledger, process, store, settings


def test_cancellation_after_cleanup_ack_cannot_publish_artifact_receipt(tmp_path: Path) -> None:
    cancelled = False
    runner, attempt, context, ledger, child, store, settings = setup(
        tmp_path, cancel=lambda: cancelled
    )
    original = ledger.record_launch

    def record(attempt_id: str, owner_token: str, event: Any) -> None:
        nonlocal cancelled
        original(attempt_id, owner_token, event)
        if event.kind is LocalLaunchKind.CLEANUP:
            cancelled = True

    ledger.record_launch = record
    with pytest.raises(api().LocalSourceError) as error:
        runner.run(attempt, context)
    assert error.value.code is LocalErrorCode.CANCELLED
    assert child.counter.read_text() == "1"
    assert not (settings.evidence_root / attempt.attempt_id / "receipt.json").exists()


@pytest.mark.parametrize("checkpoint", ["after-process", "after-cleanup-ack"])
@pytest.mark.parametrize("callback", ["cancel", "lease"])
def test_final_authority_callback_crossing_deadline_never_publishes_receipt(
    tmp_path: Path,
    checkpoint: str,
    callback: str,
) -> None:
    # Removing the AFTER-callback deadline check must let an actual exit0
    # incorrectly receive a consumable receipt. Child/Job/pipe paths stay native.
    returned = False
    crossed = False
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    context = replace(context, deadline_utc=datetime.now(UTC) + timedelta(seconds=10))
    native = child.run

    def run(command: SmartBiCommand, **kwargs: Any) -> Any:
        nonlocal returned
        outcome = native(command, **kwargs)
        assert outcome.exit_code == 0 and outcome.status.value == "succeeded"
        returned = True
        return outcome

    def authority() -> bool:
        nonlocal crossed
        reached = (
            returned
            if checkpoint == "after-process"
            else (bool(ledger.events) and ledger.events[-1].kind is LocalLaunchKind.CLEANUP)
        )
        if reached and not crossed:
            assert datetime.now(UTC) < context.deadline_utc
            time.sleep((context.deadline_utc - datetime.now(UTC)).total_seconds() + 0.03)
            crossed = True
        return callback == "lease"

    child.run = run
    if callback == "cancel":
        runner._cancel = authority
    else:
        runner._lease = authority
    if checkpoint == "after-process":
        evidence = runner.run(attempt, context)
        assert evidence.safe_error is LocalErrorCode.TIMEOUT
        assert evidence.state is LocalAttemptState.TIMED_OUT and evidence.timed_out
        assert evidence.authoritative_count is None
    else:
        with pytest.raises(api().LocalSourceError) as failure:
            runner.run(attempt, context)
        assert failure.value.code is LocalErrorCode.TIMEOUT
    assert crossed and child.counter.read_text() == "1"
    assert not (settings.evidence_root / attempt.attempt_id / "receipt.json").exists()


def test_deadline_expiring_during_preflight_never_calls_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    reserve = ledger.reserve_launch

    def reserve_then_expire(attempt_id: str, owner_token: str) -> LocalAttempt:
        reserved = reserve(attempt_id, owner_token)
        monkeypatch.setattr(api(), "_now", lambda: context.deadline_utc + timedelta(seconds=1))
        return reserved

    ledger.reserve_launch = reserve_then_expire
    with pytest.raises(api().LocalSourceError) as error:
        runner.run(attempt, context)
    assert error.value.code is LocalErrorCode.TIMEOUT
    assert child.commands == [] and not child.counter.exists()


@pytest.mark.parametrize("slack", [-1, 0])
def test_small_quota_reserves_both_retained_csv_copies_and_bounded_metadata_before_child(
    tmp_path: Path,
    slack: int,
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    # Scale only synthetic policy; no production limit changes or large files.
    source_budget = Path(sys.executable).stat().st_size
    object.__setattr__(settings.policy, "max_source_bytes", source_budget)
    reserve = ledger.reserve_launch

    def reserve_at_boundary(attempt_id: str, owner: str) -> LocalAttempt:
        result = reserve(attempt_id, owner)
        baseline = sum(p.stat().st_size for p in settings.storage_root.rglob("*") if p.is_file())
        # Eight bounded non-CSV evidence slots, each at most 128 KiB.
        object.__setattr__(
            settings.policy, "max_storage_bytes", baseline + 2 * source_budget + 1048576 + slack
        )
        return result

    ledger.reserve_launch = reserve_at_boundary
    if slack < 0:
        with pytest.raises(api().LocalSourceError) as failure:
            runner.run(attempt, context)
        assert failure.value.code is LocalErrorCode.LIMIT_EXCEEDED
        assert not child.counter.exists() and child.commands == []
        assert (settings.evidence_root / attempt.attempt_id / "claim.json").exists()
    else:
        evidence = runner.run(attempt, context)
        assert evidence.state is LocalAttemptState.EXTRACTED
        assert child.counter.read_text() == "1"
        with store.hold(attempt, evidence) as held:
            assert held.original.read() == b"synthetic,original\n"
    assert ledger.reservations == 1


def test_archive_checks_remaining_reservation_before_creating_second_csv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    source_budget = Path(sys.executable).stat().st_size
    object.__setattr__(settings.policy, "max_source_bytes", source_budget)
    reserve = ledger.reserve_launch

    def reserve_at_boundary(attempt_id: str, owner: str) -> LocalAttempt:
        result = reserve(attempt_id, owner)
        baseline = sum(p.stat().st_size for p in settings.storage_root.rglob("*") if p.is_file())
        object.__setattr__(
            settings.policy, "max_storage_bytes", baseline + 2 * source_budget + 1048576
        )
        return result

    ledger.reserve_launch = reserve_at_boundary
    artifacts = importlib.import_module("cardbi.local_validation.local_source_artifacts")
    original = artifacts._ArtifactWriter.original
    retained = settings.backup_root / "synthetic-unexpected-growth"

    def archive(writer: Any, borrowed: Any) -> Any:
        # One extra byte competes with a fully reserved quota. It must be noticed
        # BEFORE creating/writing the second retained CSV, not at output.__exit__.
        retained.write_bytes(b"x")
        return original(writer, borrowed)

    monkeypatch.setattr(artifacts._ArtifactWriter, "original", archive)
    with pytest.raises(api().LocalSourceError) as failure:
        runner.run(attempt, context)
    assert failure.value.code is LocalErrorCode.LIMIT_EXCEEDED
    assert child.counter.read_text() == "1" and ledger.reservations == 1
    assert retained.read_bytes() == b"x"
    assert not (settings.evidence_root / attempt.attempt_id / "original.csv").exists()
    assert not (settings.evidence_root / attempt.attempt_id / "receipt.json").exists()


def test_archive_rechecks_capacity_between_chunks_and_retains_partial_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path, "archive-chunks")
    source_budget = max(70000, Path(sys.executable).stat().st_size)
    object.__setattr__(settings.policy, "max_source_bytes", source_budget)
    reserve = ledger.reserve_launch

    def reserve_at_boundary(attempt_id: str, owner: str) -> LocalAttempt:
        result = reserve(attempt_id, owner)
        baseline = sum(p.stat().st_size for p in settings.storage_root.rglob("*") if p.is_file())
        object.__setattr__(
            settings.policy, "max_storage_bytes", baseline + 2 * source_budget + 1048576
        )
        return result

    ledger.reserve_launch = reserve_at_boundary
    storage_module = importlib.import_module("cardbi.local_validation.storage")
    charge = storage_module.LocalCapacityReservation.before_write
    growth = settings.backup_root / "synthetic-mid-archive-growth"

    def write_after_first_charge(capacity: Any, size: int) -> None:
        charge(capacity, size)
        if size == 65536:
            growth.write_bytes(b"x")

    monkeypatch.setattr(
        storage_module.LocalCapacityReservation, "before_write", write_after_first_charge
    )
    with pytest.raises(api().LocalSourceError) as failure:
        runner.run(attempt, context)
    assert failure.value.code is LocalErrorCode.LIMIT_EXCEEDED
    partial = settings.evidence_root / attempt.attempt_id / "original.csv"
    assert partial.stat().st_size == 65536  # second chunk must never be written
    assert growth.read_bytes() == b"x" and child.counter.read_text() == "1"
    assert (settings.temp_root / (attempt.attempt_id + ".csv")).stat().st_size == 70000
    assert not (partial.parent / "receipt.json").exists()


def test_exact_fixed_command_and_held_artifact_handoff(tmp_path: Path) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    evidence = runner.run(attempt, context)
    assert evidence.state is LocalAttemptState.EXTRACTED
    assert evidence.authoritative_count == 1 and evidence.safe_error is None
    assert evidence.cleanup.active_process_count == 0 and evidence.cleanup.containment_verified
    assert evidence.cleanup.checked_at_utc >= evidence.finished_at_utc
    assert evidence.cleanup.remote_effect_unknown is True
    assert ledger.reservations == 1 and len(child.commands) == 1
    assert [e.kind for e in ledger.events] == [
        LocalLaunchKind.CONTAINED,
        LocalLaunchKind.RESUMED,
        LocalLaunchKind.CLEANUP,
    ]
    assert child.counter.read_text() == "1"
    argv = child.commands[0].argv
    assert argv == (
        str(settings.executable),
        "businessView",
        "query",
        "--id",
        "Iff80808101836a1f6a1fe2e5018383a6702c4dc0",
        "--param",
        "刷卡机构编号=100570000001",
        "--param",
        "card_trade_time_s=2026-09-01",
        "--param",
        "card_trade_time_e=2026-09-01",
        "--output",
        str(settings.temp_root / "synthetic-attempt.csv"),
        "--account-key",
        "cardbi-v220",
        "--limit",
        "0",
    )
    with store.hold(attempt, evidence) as held:
        assert held.original.read() == b"synthetic,original\n"
        assert held.reserved_output.descriptor >= 0
        assert held.observed_version == "arbitrary future 9999.0-preview"
        assert hashlib.sha256(held.response_bytes).hexdigest() == evidence.response_sha256
        held.assert_identity()
    assert held.original.closed
    with pytest.raises(Exception):
        held.assert_identity()
    assert str(tmp_path) not in repr(evidence)
    with pytest.raises(api().LocalSourceError) as error:
        runner.run(attempt, context)
    assert error.value.code is LocalErrorCode.RETRY_CONFIRMATION_REQUIRED
    assert child.counter.read_text() == "1" and ledger.reservations == 1


@pytest.mark.parametrize("phase", ["reserve", "contained", "resumed", "cleanup"])
def test_uncertain_ledger_never_retries_or_loses_private_evidence(
    tmp_path: Path, phase: str
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    ledger.failure = phase
    with pytest.raises(api().LocalSourceError) as error:
        runner.run(attempt, context)
    assert error.value.code is LocalErrorCode.COMMIT_UNKNOWN
    assert ledger.reservations == 1
    assert (child.counter.read_text() if child.counter.exists() else "0") == (
        "1" if phase == "cleanup" else "0"
    )
    assert (settings.evidence_root / attempt.attempt_id).is_dir()
    with pytest.raises(api().LocalSourceError):
        runner.run(attempt, context)
    assert ledger.reservations == 1
    if phase == "cleanup":
        proof = runner.inspect_local_cleanup(attempt)
        assert proof.active_process_count == 0 and proof.containment_verified
        assert proof.remote_effect_unknown


@pytest.mark.parametrize("change", ["binding", "artifact", "capability", "alias", "institution"])
def test_invalid_frozen_binding_or_request_prevents_child(tmp_path: Path, change: str) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    if change in ("binding", "artifact", "capability"):
        field = {
            "binding": "binding_generation",
            "artifact": "artifact_sha256",
            "capability": "capability_sha256",
        }[change]
        attempt = replace(attempt, reuse_key=replace(attempt.reuse_key, **{field: "f" * 64}))
        ledger.attempt = attempt
    else:
        object.__setattr__(
            attempt.reuse_key.launch_key,
            "source" if change == "alias" else "institution_id",
            "injected",
        )
    with pytest.raises(api().LocalSourceError):
        runner.run(attempt, context)
    assert not child.counter.exists() and child.commands == []


@pytest.mark.parametrize(
    "scenario", ["missing-response", "bool", "mismatch", "expired", "failed-health", "flood"]
)
def test_non_authoritative_or_expired_response_is_not_extracted(
    tmp_path: Path, scenario: str
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path, scenario)
    evidence = runner.run(attempt, context)
    assert evidence.state is LocalAttemptState.FAILED and evidence.safe_error is not None
    assert evidence.authoritative_count is None
    assert child.counter.read_text() == "1" and evidence.cleanup.containment_verified
    with pytest.raises(api().LocalSourceError):
        with store.hold(attempt, evidence):
            pytest.fail("failed source became an ingestion candidate")


@pytest.mark.parametrize("scenario", ["timeout", "late", "descendant"])
def test_native_timeout_late_file_and_descendant_are_failures(
    tmp_path: Path, scenario: str
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path, scenario)
    evidence = runner.run(attempt, context)
    assert evidence.state is not LocalAttemptState.EXTRACTED
    assert evidence.authoritative_count is None and evidence.cleanup.active_process_count == 0
    assert evidence.cleanup.containment_verified and child.counter.read_text() == "1"
    if scenario == "late":
        assert evidence.exit_code == 0 and evidence.timed_out
        assert (
            settings.temp_root / "synthetic-attempt.csv"
        ).read_bytes() == b"synthetic,original\n"


@pytest.mark.parametrize("reason", ["cancel", "lease"])
def test_running_cancel_and_lease_loss_preserve_unknown_source_counts(
    tmp_path: Path, reason: str
) -> None:
    ready = tmp_path / "source-ready"
    runner, attempt, context, ledger, child, store, settings = setup(
        tmp_path,
        "timeout",
        cancel=lambda: reason == "cancel" and ready.exists(),
        lease=lambda: not (reason == "lease" and ready.exists()),
    )
    evidence = runner.run(attempt, context)
    assert evidence.safe_error is (
        LocalErrorCode.CANCELLED if reason == "cancel" else LocalErrorCode.LEASE_LOST
    )
    assert evidence.authoritative_count is None and evidence.raw_size_bytes is None
    assert evidence.cleanup.active_process_count == 0 and evidence.cleanup.containment_verified
    assert child.counter.read_text() == "1"


def test_held_reader_rejects_digest_reuse_and_original_tampering(tmp_path: Path) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    evidence = runner.run(attempt, context)
    with pytest.raises(api().LocalSourceError):
        with store.hold(attempt, replace(evidence, raw_sha256="f" * 64)):
            pytest.fail("forged digest accepted")
    with pytest.raises(api().LocalSourceError):
        with store.hold(
            replace(attempt, reuse_key=replace(attempt.reuse_key, parser_version="other")), evidence
        ):
            pytest.fail("wrong reuse identity accepted")
    original = settings.evidence_root / attempt.attempt_id / "original.csv"
    original.write_bytes(b"tampered synthetic")
    with pytest.raises(api().LocalSourceError):
        with store.hold(attempt, evidence):
            pytest.fail("tampered original accepted")


def test_task5_validation_exception_is_not_reclassified_by_held_reader(tmp_path: Path) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    evidence = runner.run(attempt, context)

    class ValidationRejected(Exception):
        pass

    with pytest.raises(ValidationRejected):
        with store.hold(attempt, evidence) as held:
            assert held.original.read() == b"synthetic,original\n"
            raise ValidationRejected("synthetic validation failure")
    assert held.original.closed


def test_cleanup_unknown_is_not_zero_or_ingestible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    process_module = importlib.import_module("cardbi.local_validation.process")
    monkeypatch.setattr(process_module._WindowsJob, "active_count", lambda job: None)
    evidence = runner.run(attempt, context)
    assert evidence.state is LocalAttemptState.UNKNOWN
    assert evidence.safe_error is LocalErrorCode.CLEANUP_UNKNOWN
    assert evidence.cleanup.active_process_count is None
    assert evidence.cleanup.containment_verified is False
    assert evidence.raw_size_bytes is None and evidence.authoritative_count is None
    proof = runner.inspect_local_cleanup(attempt)
    assert proof.active_process_count is None and proof.containment_verified is False
    with pytest.raises(api().LocalSourceError):
        with store.hold(attempt, evidence):
            pytest.fail("unknown cleanup admitted to Task5")


@pytest.mark.parametrize("standalone", [False, True])
def test_unknown_outcome_can_reconcile_current_owned_job_zero_without_promoting_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standalone: bool
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    process_module = importlib.import_module("cardbi.local_validation.process")
    kernel = process_module._kernel32()
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    handles: list[Any] = []
    native = child.run

    def run(command: SmartBiCommand, **kwargs: Any) -> Any:
        recorder = kwargs["record_contained"]

        def hold_job(contained: Any) -> None:
            handle = kernel.OpenJobObjectW(4 | 8, False, contained.containment_name)
            assert handle
            handles.append(handle)
            recorder(contained)

        kwargs["record_contained"] = hold_job
        return native(command, **kwargs)

    child.run = run
    monkeypatch.setattr(process_module._WindowsJob, "active_count", lambda job: None)
    try:
        evidence = runner.run(attempt, context)
        assert evidence.state is LocalAttemptState.UNKNOWN
        assert evidence.cleanup.active_process_count is None
        target = (
            importlib.import_module(
                "cardbi.local_validation.native_cleanup"
            ).ProtectedLocalNativeCleanupInspector(store)
            if standalone
            else runner
        )
        proof = target.inspect_local_cleanup(attempt)
        assert proof.active_process_count == 0 and proof.containment_verified is True
        assert proof.remote_effect_unknown is True
        assert evidence.state is LocalAttemptState.UNKNOWN and evidence.authoritative_count is None
        with pytest.raises(api().LocalSourceError):
            with store.hold(attempt, evidence):
                pytest.fail("cleanup reconciliation promoted source completeness")
        assert child.counter.read_text() == "1" and ledger.reservations == 1
    finally:
        for handle in handles:
            kernel.TerminateJobObject(handle, 1)
            kernel.CloseHandle(handle)


@pytest.mark.parametrize("standalone", [False, True])
def test_actual_owner_crash_before_final_record_reconciles_only_live_owned_job_zero(
    tmp_path: Path,
    standalone: bool,
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    target = (
        importlib.import_module(
            "cardbi.local_validation.native_cleanup"
        ).ProtectedLocalNativeCleanupInspector(store)
        if standalone
        else runner
    )
    driver = r"""
import sys, pickle, os, time
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from tests.unit.local_validation.test_source import MemoryLedger, NativeFakeSource, protected_facts, abundant_space
from cardbi.local_validation.source import PersonalLocalSourceRunner, LocalSourceArtifactStore
settings, attempt, context, root = pickle.loads(sys.stdin.buffer.read())
def phase(value):
    (root / "crash-phase").write_text(value)

class DiagnosticSource(NativeFakeSource):
    def run(self, command, **kwargs):
        phase("supervision")
        record = kwargs["record_contained"]
        def contained(child):
            phase("containment-callback")
            record(child)
            phase("contained-durable")
        kwargs["record_contained"] = contained
        return super().run(command, **kwargs)

def cancel():
    if (root / "source-ready").exists():
        phase("source-ready")
        (root / "crash-checkpoint").write_text("ready")
        until = time.monotonic() + 15
        while not (root / "crash-release").exists() and time.monotonic() < until:
            time.sleep(.01)
        os._exit(77)
    return False
phase("runner")
PersonalLocalSourceRunner(settings, MemoryLedger(attempt),
    # Crash inspection needs a live contained child, not the separate two-second
    # timeout fixture (which includes durable containment before child resume).
    process_supervisor=DiagnosticSource(root, "crash-inspection"),
    artifact_store=LocalSourceArtifactStore(settings, acl_reader=protected_facts),
    acl_reader=protected_facts, free_bytes=abundant_space,
    cancellation_requested=cancel, lease_valid=lambda: True).run(attempt, context)
"""
    process_module = importlib.import_module("cardbi.local_validation.process")
    kernel = process_module._kernel32()
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    owner = subprocess.Popen(
        [sys.executable, "-I", "-c", driver, str(Path.cwd() / "src"), str(Path.cwd())],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    job = None
    direct_process = None
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    inspection_facts: list[dict[str, Any]] = []

    def inspect_with_safe_facts(phase: str) -> Any:
        # Observe only closed native facts at the actual rejection boundary.
        # Do not log identities, paths, timestamps, or exception values/text.
        def trace(frame: Any, event: str, _arg: Any) -> Any:
            if event == "exception" and frame.f_code.co_name == "inspect_local_cleanup":
                values = frame.f_locals
                fact: dict[str, Any] = {"phase": phase, "guard_line": frame.f_lineno}
                fact["native_last_error"] = ctypes.get_last_error()
                handle = values.get("handle")
                fact["pid_handle_opened"] = bool(handle)
                born = values.get("born")
                if born is not None:
                    fact["creation_matches"] = (
                        (born.dwHighDateTime << 32) | born.dwLowDateTime
                    ) == values.get("created")
                if handle:
                    fact["pid_wait_status"] = kernel.WaitForSingleObject(handle, 0)
                accounting = values.get("accounting")
                if accounting is not None:
                    fact["active_count"] = accounting.active_processes
                limits = values.get("limits")
                if limits is not None:
                    fact["kill_on_close"] = bool(limits.basic.limit_flags & 0x2000)
                    fact["breakaway"] = bool(limits.basic.limit_flags & 0x1800)
                inspection_facts.append(fact)
            return trace

        previous = sys.gettrace()
        try:
            sys.settrace(trace)
            result = target.inspect_local_cleanup(attempt)
        finally:
            sys.settrace(previous)
        print("CRASH_INSPECTION_FACTS", inspection_facts)
        return result

    try:
        assert owner.stdin is not None
        owner.stdin.write(pickle.dumps((settings, attempt, context, tmp_path)))
        owner.stdin.close()
        until = time.monotonic() + 15
        while not (tmp_path / "crash-checkpoint").exists() and time.monotonic() < until:
            assert owner.poll() is None
            time.sleep(0.02)
        assert (tmp_path / "crash-checkpoint").exists(), {
            "phase": (tmp_path / "crash-phase").read_text()
            if (tmp_path / "crash-phase").exists()
            else "not-started",
            "contained_record": (
                settings.evidence_root / attempt.attempt_id / "contained.json"
            ).exists(),
            "source_counter": child.counter.exists(),
        }
        with store._read_contained(attempt) as (contained, _, check):
            job = kernel.OpenJobObjectW(4 | 8, False, contained["child"]["containment_name"])
            assert job
            # Keep the exact direct process object alive across owner exit and
            # termination. A named Job query handle alone does not pin its PID.
            direct_process = kernel.OpenProcess(0x101000, False, contained["child"]["process_id"])
            assert direct_process
            born, exited, kt, ut = (wintypes.FILETIME() for _ in range(4))
            assert kernel.GetProcessTimes(
                direct_process,
                ctypes.byref(born),
                ctypes.byref(exited),
                ctypes.byref(kt),
                ctypes.byref(ut),
            )
            creation_matches = ((born.dwHighDateTime << 32) | born.dwLowDateTime) == contained[
                "child"
            ]["creation_time"]
            assert creation_matches
            check()
        (tmp_path / "crash-release").write_text("release")
        assert owner.wait(timeout=10) == 77
        assert not (settings.evidence_root / attempt.attempt_id / "record.json").exists()
        assert inspect_with_safe_facts("before-terminate").active_process_count is None
        assert kernel.TerminateJobObject(job, 1)
        until = time.monotonic() + 5
        accounting = process_module._JobAccounting()
        while time.monotonic() < until:
            assert kernel.QueryInformationJobObject(
                job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
            )
            if accounting.active_processes == 0:
                break
            time.sleep(0.02)
        assert accounting.active_processes == 0
        inspection_facts.append(
            {
                "phase": "first-accounting-zero-held-process",
                "pid_wait_status": kernel.WaitForSingleObject(direct_process, 0),
            }
        )
        # Job active0 can precede process-object signaling. This is ONE bounded
        # native completion barrier, not retries of the cleanup proof inspector.
        assert kernel.WaitForSingleObject(direct_process, 5000) == 0
        ctypes.set_last_error(0)
        observed = kernel.OpenProcess(0x101000, False, contained["child"]["process_id"])
        snapshot: dict[str, Any] = {
            "phase": "after-job-zero-and-direct-signaled",
            "pid_handle_opened": bool(observed),
            "native_last_error": ctypes.get_last_error(),
        }
        if observed:
            try:
                snapshot["pid_wait_status"] = kernel.WaitForSingleObject(observed, 0)
            finally:
                kernel.CloseHandle(observed)
        inspection_facts.append(snapshot)
        assert snapshot["pid_handle_opened"] and snapshot.get("pid_wait_status") == 0, (
            inspection_facts
        )
        proof = inspect_with_safe_facts("after-accounting-zero")
        assert proof.active_process_count == 0 and proof.containment_verified, inspection_facts
        assert proof.remote_effect_unknown
        with pytest.raises(api().LocalSourceError):
            runner.run(attempt, context)
        assert child.counter.read_text() == "1" and ledger.reservations == 0
    finally:
        if job:
            kernel.TerminateJobObject(job, 1)
            kernel.CloseHandle(job)
        if direct_process:
            kernel.CloseHandle(direct_process)
        if owner.poll() is None:
            owner.kill()
        owner.wait(timeout=10)


def test_no_arbitrary_argv_and_unavailable_native_acl_fails_closed(tmp_path: Path) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    with pytest.raises(TypeError):
        runner.run(attempt, context, argv=("injected",))
    unsafe_store = api().LocalSourceArtifactStore(settings, acl_reader=lambda path: None)
    with pytest.raises(api().LocalSourceError):
        with unsafe_store.hold(attempt, None):
            pytest.fail("missing ACL/evidence accepted")
    assert child.commands == []
