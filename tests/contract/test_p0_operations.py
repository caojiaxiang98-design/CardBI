"""Deferred CLI tests: validate before effects; assert bounded safe output."""

import builtins
import json
import sys

import pytest

from cardbi.config.database import DatabaseRole
from cardbi.operations.p0_validate import ExitCode, _projection_report, main
from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.binding import P0CapabilityBinding
from cardbi.p0.report import P0Counts, build_report


MANIFEST = build_round3_manifest()
IDENTITY = ["--campaign-id", MANIFEST.campaign_id, "--manifest-sha256", MANIFEST.manifest_sha256]


class Backend:
    def __init__(self, role):
        self.role = role
        self.calls = []

    def readiness(self):
        self.calls.append("readiness")
        return {
            "ready": False,
            "capability_state": "unavailable",
            "readiness_sha256": None,
            "attestation_sha256": None,
            "finding_codes": ["probe_unavailable"],
            "unit_count": None,
            "census": None,
        }

    def report(self):
        self.calls.append("report")
        return build_report(MANIFEST, None)

    def execute_next(self):
        self.calls.append("execute_next")
        return ExitCode.STOPPED, {"ordinal": None, "display_state": "failed"}

    def ingest(self, ordinal):
        self.calls.append(("ingest", ordinal))
        return ExitCode.UNRESOLVED, {"ordinal": ordinal, "display_state": "unresolved"}

    def close(self):
        pass


def configured(monkeypatch, tmp_path):
    root = tmp_path / "managed-evidence"
    root.mkdir()
    monkeypatch.setenv("CARDBI_P0_EVIDENCE_ROOT", str(root))
    monkeypatch.setenv("CARDBI_P0_MANAGED_NODE", "approved")
    # Windows pytest temp roots can live in a personal profile. Substitute
    # only that classification for controlled synthetic files, not traversal.
    monkeypatch.setattr("cardbi.operations.p0_validate._personal_path", lambda path: False)
    return root


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["unknown"],
        ["status"],
        ["status", "--campaign-id", MANIFEST.campaign_id],
        ["status", *IDENTITY, "--extra", "secret"],
        ["status", *IDENTITY, "--ordinal", "1"],
        ["ingest", *IDENTITY, "--ordinal", "0"],
        ["ingest", *IDENTITY, "--ordinal", "15"],
        ["ingest", *IDENTITY, "--ordinal", "01"],
        ["execute-next", *IDENTITY, "--role", "migration"],
        ["status", *IDENTITY, "--manifest-sha256", "a" * 64],
        ["--help"],
    ],
)
def test_invalid_arguments_never_construct_backend(argv, capsys):
    def forbidden(role):
        raise AssertionError("side effect before validation")

    assert main(argv, backend_factory=forbidden) == 10
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err) == {
        "schema_version": 1,
        "event": "P0_ERROR",
        "command": "invalid",
        "exit_code": 10,
        "safe_error_code": "INVALID_ARGUMENT",
    }


@pytest.mark.parametrize(
    "command,role,code",
    [
        ("readiness", DatabaseRole.OPERATOR, 20),
        ("status", DatabaseRole.OPERATOR, 50),
        ("execute-next", DatabaseRole.COLLECTOR, 30),
        ("ingest", DatabaseRole.INGESTION, 50),
    ],
)
def test_role_mapping_bounded_commands_and_safe_stdout(command, role, code, capsys):
    backend = Backend(role)
    requested = []

    def factory(actual):
        requested.append(actual)
        return backend

    argv = [command, *IDENTITY]
    if command == "ingest":
        argv += ["--ordinal", "1"]
    assert main(argv, backend_factory=factory) == code
    assert requested == [role]
    assert len(backend.calls) == 1
    output = capsys.readouterr()
    assert output.err == ""
    payload = json.loads(output.out)
    assert set(payload) == {"schema_version", "event", "command", "exit_code", "payload"}
    assert payload["event"] == "P0_RESULT"


def test_wrong_backend_role_is_rejected_before_command(capsys):
    backend = Backend(DatabaseRole.MIGRATION)
    assert main(["status", *IDENTITY], backend_factory=lambda role: backend) == 10
    assert backend.calls == []
    assert "migration" not in capsys.readouterr().err


def test_manifest_is_offline_and_exclusively_writes_managed_path(monkeypatch, tmp_path, capsys):
    root = configured(monkeypatch, tmp_path)
    target = root / "manifest.json"
    assert (
        main(
            ["manifest", "--output", str(target)],
            backend_factory=lambda role: pytest.fail("manifest accessed DB"),
        )
        == 0
    )
    assert target.read_bytes() == MANIFEST.to_json_bytes()
    assert str(target) not in capsys.readouterr().out
    assert main(["manifest", "--output", str(target)]) == 10


@pytest.mark.parametrize("name", ["../outside.json", ".env", "data.csv", "config.json"])
def test_forbidden_output_rejected_before_backend(monkeypatch, tmp_path, name):
    root = configured(monkeypatch, tmp_path)
    assert (
        main(
            ["report", *IDENTITY, "--output", str(root / name)],
            backend_factory=lambda role: pytest.fail("unsafe path accessed DB"),
        )
        == 10
    )


def test_report_writes_canonical_json_and_unavailable_exit(monkeypatch, tmp_path):
    root = configured(monkeypatch, tmp_path)
    backend = Backend(DatabaseRole.OPERATOR)
    target = root / "report.json"
    assert (
        main(["report", *IDENTITY, "--output", str(target)], backend_factory=lambda role: backend)
        == 50
    )
    assert json.loads(target.read_bytes())["totals"]["raw_count"]["value"] is None


def test_exception_details_never_escape(capsys):
    def fail(role):
        raise RuntimeError("sensitive synthetic detail")

    assert main(["status", *IDENTITY], backend_factory=fail) == 60
    captured = capsys.readouterr()
    assert "sensitive" not in captured.out + captured.err
    assert json.loads(captured.err)["safe_error_code"] == "INTERNAL"


def test_personal_output_root_is_rejected(monkeypatch):
    monkeypatch.setenv("CARDBI_P0_MANAGED_NODE", "approved")
    personal = "/" + "home/synthetic/evidence"
    monkeypatch.setenv("CARDBI_P0_EVIDENCE_ROOT", personal)
    assert main(["manifest", "--output", personal + "/manifest.json"]) == 10


def test_status_report_do_not_load_runner_or_source_secret(monkeypatch):
    from cardbi.connector.smartbi.settings import SmartBiSecret

    monkeypatch.setattr(SmartBiSecret, "from_env", lambda: pytest.fail("source secret loaded"))
    before = set(sys.modules)
    original = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name.endswith(("runner", "service")) and "connector.smartbi" in name:
            raise AssertionError("source module loaded")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded)
    backend = Backend(DatabaseRole.OPERATOR)
    assert main(["status", *IDENTITY], backend_factory=lambda role: backend) == 50
    assert not any(
        name.endswith("runner") and "smartbi" in name for name in set(sys.modules) - before
    )


@pytest.mark.parametrize("code,state", [(0, "raw_complete"), (40, "failed"), (50, "unresolved")])
def test_source_outcome_exit_mapping(code, state, capsys):
    backend = Backend(DatabaseRole.COLLECTOR)
    backend.execute_next = lambda: (ExitCode(code), {"ordinal": 1, "display_state": state})
    assert main(["execute-next", *IDENTITY], backend_factory=lambda role: backend) == code
    assert json.loads(capsys.readouterr().out)["payload"] == {"ordinal": 1, "display_state": state}


def test_untrusted_readiness_findings_cannot_leak(capsys):
    backend = Backend(DatabaseRole.OPERATOR)
    payload = backend.readiness()
    payload["finding_codes"] = ["synthetic-sensitive-detail"]
    backend.readiness = lambda: payload
    assert main(["readiness", *IDENTITY], backend_factory=lambda role: backend) == 60
    output = capsys.readouterr()
    assert "synthetic" not in output.out + output.err


def test_declared_wrong_role_is_rejected_before_backend(monkeypatch):
    monkeypatch.setenv("CARDBI_P0_ROLE", "migration")
    assert (
        main(
            ["status", *IDENTITY],
            backend_factory=lambda role: pytest.fail("role mismatch side effect"),
        )
        == 10
    )


def _projected_row(ordinal, **changes):
    scope = MANIFEST.units[ordinal - 1]
    row = {
        "ordinal": ordinal,
        "source_resource_id": scope.batch_identity.source_resource_id,
        "institution_id": scope.batch_identity.institution_id,
        "business_date": scope.batch_identity.business_date,
        "control_state": "registered",
        "formal_launch_consumed": 0,
        "source_effect": "not_attempted",
        "raw_state": "absent",
        "input_state": "absent",
        "derived_state": "not_attempted",
        "source_attempt_count": 0,
        "contained_child_launch_count": 0,
        "cli_row_count": None,
        "cli_total_rows": None,
        "parsed_row_count": None,
        "manifest_raw_row_count": None,
        "input_raw_count": None,
        "input_parsed_count": None,
        "accepted_count": None,
        "duplicate_count": None,
        "conflict_count": None,
        "quarantined_count": None,
        "raw_identity": None,
        "input_identity": None,
        "run_identity": None,
        "cli_artifact_sha256": None,
        "cli_version": None,
        "attestation_version": None,
        **{name: None for name in P0CapabilityBinding.__dataclass_fields__},
    }
    row.update(changes)
    return row


def _projected_summary(rows):
    return {
        "unit_count": 14,
        "formal_launch_consumed_count": sum(row["formal_launch_consumed"] for row in rows),
        "raw_complete_count": sum(row["raw_state"] == "complete" for row in rows),
        "input_committed_count": sum(row["input_state"] == "committed" for row in rows),
        "halted_count": sum(row["control_state"] == "halted" for row in rows),
        "intent_count": sum(row["run_identity"] is not None for row in rows),
        "continuation_count": 0,
    }


def test_safe_projection_preserves_failed_axis_and_durable_quality_evidence():
    rows = [_projected_row(n) for n in range(1, 15)]
    rows[0] = _projected_row(
        1,
        control_state="halted",
        formal_launch_consumed=1,
        source_effect="failed",
        raw_state="failed",
        input_state="unknown",
        derived_state="failed",
        source_attempt_count=1,
        contained_child_launch_count=0,
        run_identity="a" * 64,
        cli_artifact_sha256="b" * 64,
        cli_version="1.2.3",
    )
    rows[1] = _projected_row(
        2,
        control_state="complete",
        formal_launch_consumed=1,
        source_effect="attempted",
        raw_state="complete",
        input_state="committed",
        derived_state="input_committed",
        source_attempt_count=1,
        contained_child_launch_count=1,
        cli_row_count=4,
        cli_total_rows=4,
        parsed_row_count=4,
        manifest_raw_row_count=4,
        input_raw_count=4,
        input_parsed_count=4,
        accepted_count=3,
        duplicate_count=1,
        conflict_count=0,
        quarantined_count=0,
        raw_identity="c" * 64,
        input_identity="d" * 64,
        run_identity="e" * 64,
        cli_artifact_sha256="f" * 64,
        cli_version="1.2.3",
    )
    rows[2] = _projected_row(
        3,
        control_state="halted",
        formal_launch_consumed=1,
        source_effect="attempted",
        raw_state="absent",
        input_state="unknown",
        derived_state="source_attempted",
        source_attempt_count=1,
        contained_child_launch_count=0,
        run_identity="1" * 64,
        cli_artifact_sha256="2" * 64,
        cli_version="1.2.3",
    )
    report = _projection_report(rows, _projected_summary(rows))
    assert report.units[0].display_state == "failed"
    assert report.units[0].input_state.value == "unknown"
    assert report.units[1].counts == P0Counts(4, 4, 4, 4, 3, 1, 0, 0)
    assert report.units[2].display_state == "source_attempted"
    payload = report.mapping()["units"][1]
    assert payload["formal_launch_consumed"] is True
    assert payload["source_attempt_count"] == 1
    assert payload["contained_child_launch_count"] == 1
    assert "path" not in json.dumps(payload)
