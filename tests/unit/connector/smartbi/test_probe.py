"""Synthetic bounded probes never acquire managed effects."""

from dataclasses import replace
from datetime import date
import inspect
import json
import csv
from contextlib import nullcontext
from pathlib import Path
import os

import pytest

from cardbi.connector.smartbi.probe import SmartBiCliProbe, SmartBiProbeSummary
from cardbi.connector.smartbi.service import SmartBiCliExtractor
from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.connector.smartbi.runner import ProcessOutcome, ProcessStatus
from cardbi.connector.smartbi.runner import SmartBiProcessRunner
from cardbi.contracts.card_order2 import CARD_ORDER2_COLUMNS
from cardbi.operations.smartbi_probe import probe_request

SYNTHETIC_CREDENTIAL = "synthetic"
SYNTHETIC_CREDENTIAL_2 = "synthetic-only"


def replace_at_output_handoff(path, monkeypatch):
    """Real atomic substitution; Windows must deny it while the reservation lives."""
    replacement = path.with_name("substituted-source.csv")
    replacement.write_bytes(path.read_bytes().replace(b"synthetic", b"replacement", 1))
    replacement_details = replacement.lstat()
    try:
        os.replace(replacement, path)
    except OSError:
        assert os.name == "nt", "unexpected substitution failure outside Windows"
        # Windows denies real replacement while the descriptor lives. Supply a
        # different named identity to exercise production reconciliation too;
        # do not manufacture the expected exception in the test boundary.
        original_lstat = Path.lstat

        def substituted_identity(self, *args, **kwargs):
            return replacement_details if self == path else original_lstat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", substituted_identity)


@pytest.mark.parametrize("handoff", ["normalization", "snapshot"])
def test_probe_rejects_reserved_output_substitution_at_handoff(
    synthetic_runtime, monkeypatch, handoff
):
    import cardbi.connector.smartbi.probe as module

    runtime = synthetic_runtime
    runner = SyntheticRunner(runtime.now)
    attacked = []
    target = "normalize_probe_result" if handoff == "normalization" else "canonicalize_smartbi_csv"
    original = getattr(module, target)

    def substitute(*args, **kwargs):
        attacked.append(True)
        replace_at_output_handoff(args[2] if handoff == "normalization" else args[0], monkeypatch)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, target, substitute)
    probe = SmartBiCliProbe(
        settings=runtime.settings,
        profile_binding=runtime.binding(),
        artifact_inspector=runtime.inspector,
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
    )
    result = probe.probe(
        probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23)), limit=1
    )
    assert result.safe_error_code == "SMARTBI_OUTPUT_IDENTITY_MISMATCH", result
    assert attacked == [True]
    assert len(runner.calls) == 1
    assert list(runtime.settings.staging_root.iterdir()) == []
    assert not runtime.settings.raw_root.exists()


def test_default_runner_reuses_caller_held_existing_profile(synthetic_runtime):
    runtime = synthetic_runtime
    binding = runtime.binding()
    runner = SmartBiProcessRunner(
        profile_binding=binding,
        executable=runtime.settings.executable,
        executable_sha256=runtime.settings.executable_sha256,
    )
    with binding.hold() as root:
        with runner._held_home() as (runner_root, lease):
            assert runner_root == root
            assert lease is binding
            lease.assert_identity()
        binding.assert_identity()


class SyntheticRunner:
    """Only the process boundary is synthetic; all contract/CSV checks run."""

    def __init__(self, now, *, rows=1, total=50, field=None, failure=None, payload_change=None):
        self.now, self.rows, self.total = now, rows, total
        self.field, self.failure, self.payload_change = field, failure, payload_change
        self.calls = []

    def run(self, command, timeout, *, launch_guard=nullcontext):
        self.calls.append(command)
        with launch_guard():
            pass
        output = Path(command.argv[command.argv.index("--output") + 1])
        with output.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(CARD_ORDER2_COLUMNS)
            for _ in range(self.rows):
                row = ["synthetic"] * 29
                row[0], row[4], row[21] = "2026/09/23 09:00", "synthetic-inst", "123456******7890"
                if self.field:
                    row[self.field[0]] = self.field[1]
                writer.writerow(row)
        if self.failure:
            raise self.failure
        payload = {
            "ok": True,
            "data": {"outputPath": str(output), "rowCount": self.rows},
            "meta": {"totalRows": self.total},
        }
        if self.payload_change:
            self.payload_change(payload)
        return ProcessOutcome(
            ProcessStatus.SUCCEEDED,
            json.dumps(payload).encode(),
            b"synthetic-private-diagnostic",
            0,
            self.now,
            self.now,
            False,
            True,
        )


def test_partial_probe_passes_real_contracts_and_deletes_every_export(synthetic_runtime):
    runtime = synthetic_runtime
    runner = SyntheticRunner(runtime.now)
    probe = SmartBiCliProbe(
        settings=runtime.settings,
        profile_binding=runtime.binding(),
        artifact_inspector=runtime.inspector,
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
    )
    summary = probe.probe(
        probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23)), limit=1
    )
    assert summary.state == "validated", summary
    assert (summary.returned_rows, summary.total_rows) == (1, 50)
    assert summary.encoding_status == "utf-8"
    assert len(runner.calls) == 1
    assert runner.calls[0].argv[-2:] == ("--limit", "1")
    assert list(runtime.settings.staging_root.iterdir()) == []
    assert not runtime.settings.raw_root.exists()
    assert "synthetic-private" not in repr(summary) + summary.canonical_json()


def test_probe_callback_cancellation_after_launch_cleans_without_retry(synthetic_runtime):
    runtime = synthetic_runtime
    runner = SyntheticRunner(runtime.now)
    probe = SmartBiCliProbe(
        settings=runtime.settings,
        profile_binding=runtime.binding(),
        artifact_inspector=runtime.inspector,
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
        cancellation_requested=lambda: bool(runner.calls),
    )
    result = probe.probe(
        probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23)), limit=1
    )
    assert result.safe_error_code == "SMARTBI_CANCELLED"
    assert len(runner.calls) == 1
    assert list(runtime.settings.staging_root.iterdir()) == []


def test_probe_rejects_output_identity_disagreement_and_cleans(synthetic_runtime):
    runtime = synthetic_runtime
    runner = SyntheticRunner(
        runtime.now,
        payload_change=lambda payload: payload["data"].update(
            outputPath="synthetic-private-wrong-output"
        ),
    )
    probe = SmartBiCliProbe(
        settings=runtime.settings,
        profile_binding=runtime.binding(),
        artifact_inspector=runtime.inspector,
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
    )
    summary = probe.probe(
        probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23)), limit=1
    )
    assert summary.safe_error_code == "SMARTBI_OUTPUT_IDENTITY_MISMATCH"
    assert "synthetic-private" not in summary.canonical_json()
    assert list(runtime.settings.staging_root.iterdir()) == []


@pytest.mark.parametrize(
    "field",
    [(0, "2026/09/24 09:00"), (0, "unparseable"), (4, "wrong-inst"), (21, "4111" + "1111" * 3)],
)
def test_probe_source_security_failure_never_retries_or_retains(synthetic_runtime, field):
    runtime = synthetic_runtime
    runner = SyntheticRunner(runtime.now, field=field)
    probe = SmartBiCliProbe(
        settings=runtime.settings,
        profile_binding=runtime.binding(),
        artifact_inspector=runtime.inspector,
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
    )
    summary = probe.probe(
        probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23)), limit=1
    )
    assert summary.state == "failed"
    assert summary.safe_error_code == "SMARTBI_PROBE_VALIDATION_FAILED"
    assert len(runner.calls) == 1
    assert list(runtime.settings.staging_root.iterdir()) == []
    assert field[1] not in summary.canonical_json()


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("synthetic-private"), KeyboardInterrupt(), SystemExit(), GeneratorExit()],
)
def test_probe_cleans_after_process_exception_or_cancellation(synthetic_runtime, failure):
    runtime = synthetic_runtime
    runner = SyntheticRunner(runtime.now, failure=failure)
    probe = SmartBiCliProbe(
        settings=runtime.settings,
        profile_binding=runtime.binding(),
        artifact_inspector=runtime.inspector,
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
    )
    request = probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23))
    if isinstance(failure, Exception):
        assert probe.probe(request, limit=1).state == "failed"
    else:
        with pytest.raises(type(failure)):
            probe.probe(request, limit=1)
    assert len(runner.calls) == 1
    assert list(runtime.settings.staging_root.iterdir()) == []


@pytest.mark.parametrize(("rows", "total"), [(2, 50), (1, 0)])
def test_probe_rejects_over_limit_or_contradictory_counts(synthetic_runtime, rows, total):
    runtime = synthetic_runtime
    runner = SyntheticRunner(runtime.now, rows=rows, total=total)
    probe = SmartBiCliProbe(
        settings=runtime.settings,
        profile_binding=runtime.binding(),
        artifact_inspector=runtime.inspector,
        clock=lambda: runtime.now,
        runner_factory=lambda _: runner,
    )
    summary = probe.probe(
        probe_request("card_order2.v1", "synthetic-inst", date(2026, 9, 23)), limit=1
    )
    assert summary.safe_error_code == "SMARTBI_ROW_COUNT_MISMATCH"
    assert len(runner.calls) == 1
    assert list(runtime.settings.staging_root.iterdir()) == []


def test_managed_profile_cannot_construct_probe(synthetic_runtime):
    runtime = synthetic_runtime
    with pytest.raises(ValueError, match="SMARTBI_PROBE_MODE_INVALID"):
        SmartBiCliProbe(
            settings=replace(runtime.settings, profile_mode=SmartBiProfileMode.MANAGED_SERVICE),
            profile_binding=runtime.binding(SmartBiProfileMode.MANAGED_SERVICE),
            artifact_inspector=runtime.inspector,
            clock=lambda: runtime.now,
        )


def test_probe_rejects_profile_from_different_approved_root(synthetic_runtime):
    runtime = synthetic_runtime
    with pytest.raises(ValueError, match="SMARTBI_PROBE_BINDING_INVALID"):
        SmartBiCliProbe(
            settings=replace(
                runtime.settings, profile_root=runtime.settings.profile_root / "other"
            ),
            profile_binding=runtime.binding(),
            artifact_inspector=runtime.inspector,
            clock=lambda: runtime.now,
        )


def test_constructor_has_no_plaintext_or_managed_probe_escape() -> None:
    assert "secret" not in inspect.signature(SmartBiCliExtractor).parameters
    assert "credential_factory" not in inspect.signature(SmartBiCliExtractor).parameters
    assert "publisher" not in inspect.signature(SmartBiCliProbe).parameters
    assert "ledger" not in inspect.signature(SmartBiCliProbe).parameters


def test_plaintext_profile_creation_is_retired(tmp_path) -> None:
    from cardbi.connector.smartbi.credentials import temporary_cli_home, CredentialSetupError
    from cardbi.connector.smartbi.settings import SmartBiSecret

    secret = SmartBiSecret(SYNTHETIC_CREDENTIAL, SYNTHETIC_CREDENTIAL_2, "https://offline.invalid")

    class Lease:
        def assert_identity(self):
            pass

    class Security:
        def restrict_path(self, *args, **kwargs):
            pass

        def hold_directory(self, *args):
            return nullcontext(Lease())

        def write_new_file(self, lease, path, content):
            path.write_bytes(content)

    with pytest.raises(CredentialSetupError, match="plaintext_profile_retired"):
        with temporary_cli_home(tmp_path, secret, path_security=Security()):
            pytest.fail("legacy profile creation must be impossible")
    assert list(tmp_path.iterdir()) == []


def test_summary_is_only_canonical_safe_state() -> None:
    summary = SmartBiProbeSummary("validated", 1, 50, "valid", "utf-8", "a" * 64, "b" * 64, None)
    assert json.loads(summary.canonical_json())["returned_rows"] == 1
    assert "validated" in summary.canonical_json()
    assert "package" not in summary.canonical_json()


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "synthetic-private-path"},
        {"encoding_status": "private"},
        {"artifact_sha256": "private"},
        {"returned_rows": True},
        {"safe_error_code": "native diagnostic with private values"},
    ],
)
def test_summary_rejects_unprojected_values(changes) -> None:
    summary = SmartBiProbeSummary("validated", 1, 50, "valid", "utf-8", "a" * 64, "b" * 64, None)
    with pytest.raises(ValueError):
        replace(summary, **changes)


@pytest.mark.parametrize("day", range(1, 8))
def test_frozen_dates_rejected_before_launch(day) -> None:
    from cardbi.connector.smartbi.probe import validate_probe_request
    from cardbi.operations.smartbi_probe import probe_request

    request = probe_request("card_order2.v1", "synthetic-inst", date(2026, 8, day))
    with pytest.raises(ValueError, match="SMARTBI_PROBE_FROZEN_PERIOD"):
        validate_probe_request(request, limit=1)


@pytest.mark.parametrize("limit", [0, -1, 1001, True])
def test_invalid_limits_rejected(limit) -> None:
    from cardbi.connector.smartbi.probe import validate_probe_request
    from cardbi.operations.smartbi_probe import probe_request

    request = probe_request("card_order2.v1", "synthetic-inst", date(2026, 8, 8))
    with pytest.raises(ValueError):
        validate_probe_request(request, limit=limit)
    with pytest.raises(ValueError):
        validate_probe_request(replace(request, source_parameters={}), limit=1)
