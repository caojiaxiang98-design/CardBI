from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest


SYNTHETIC_CREDENTIAL = "smartbi-synthetic"
SYNTHETIC_CREDENTIAL_2 = "collector-synthetic"
SYNTHETIC_CREDENTIAL_3 = "must-not-be-forwarded"
SYNTHETIC_CREDENTIAL_4 = "must-not-be-forwarded"


ROOT = Path(__file__).parents[2]
RUNNER = ROOT / "ops" / "smartbi" / "invoke-cardbi-extraction.ps1"


@pytest.fixture(scope="module")
def fake_executable(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("fake-managed-process")
    source = root / "FakeManagedProcess.cs"
    executable = root / "fake-managed-process.exe"
    source.write_text(
        r"""
using System;
using System.Linq;
using System.Threading;
public static class Program {
  public static int Main(string[] args) {
    string scenario = Environment.GetEnvironmentVariable("CARDBI_SMARTBI_NODE_ID") ?? "success";
    if (args.Length == 1 && args[0] == "--version") {
      if (scenario == "environment_separation" && Environment.GetEnvironmentVariable("CARDBI_SMARTBI_PASSWORD") != null) return 73;
      if (scenario == "version_timeout") { Thread.Sleep(10000); return 0; }
      if (scenario == "version_oversized") { Console.Write(new string('V', 70000)); return 0; }
      if (scenario == "wrong_python_version") { Console.WriteLine("Python 3.13.9"); return 0; }
      Console.WriteLine("Python 3.14.0"); return 0;
    }
    if (args.Contains("-c")) {
      if (scenario == "environment_separation" && Environment.GetEnvironmentVariable("CARDBI_MYSQL_COLLECTOR_PASSWORD") != null) return 73;
      if (scenario == "import_timeout") { Thread.Sleep(10000); return 0; }
      if (scenario == "import_oversized") { Console.Write(new string('I', 70000)); return 0; }
      if (scenario == "wrong_cardbi_version") {
        Console.WriteLine("{\"marker\":\"CARDBI_IMPORT_OK\",\"version\":\"9.9.9\",\"origin\":\"C:\\\\invalid\"}");
        return 0;
      }
      string root = Environment.GetEnvironmentVariable("CARDBI_DISTRIBUTION_ROOT") ?? "";
      if (scenario == "wrong_origin") root = @"C:\Sensitive\unapproved\site-packages";
      Console.WriteLine("{\"marker\":\"CARDBI_IMPORT_OK\",\"version\":\"0.1.0\",\"origin\":\"" + root.Replace("\\", "\\\\") + "\"}");
      return 0;
    }
    if (scenario == "timeout") { Thread.Sleep(10000); return 0; }
    if (scenario == "oversized") { Console.Write(new string('X', 70000)); return 0; }
    if (scenario == "stderr_only") { Console.Error.Write(@"C:\Sensitive\private\failure.py"); return 30; }
    if (scenario == "stderr_success") { Console.Error.Write(@"C:\Sensitive\private\failure.py"); return 0; }
    if (scenario == "empty_known_failure") { return 20; }
    if (scenario == "unsafe_stdout") { Console.WriteLine("{\"event\":\"PACKAGE_READY\",\"path\":\"C:\\\\Sensitive\"}"); return 0; }
    if (scenario.StartsWith("hostile_event_")) {
      string field = scenario.Substring("hostile_event_".Length);
      string payload = "{\"event\":\"SMARTBI_HEALTH\",\"run_id\":\"01K6MN9Q000000000000000000\",\"source_alias\":\"source.card-order2\",\"institution_alias\":\"institution.0123456789abcdef\",\"business_date\":\"2026-08-01\",\"state\":\"healthy\",\"tool_expiry_state\":\"healthy\",\"credential_expiry_state\":\"healthy\",\"disk_status\":\"healthy\",\"consecutive_transient_failures\":0,\"alert_codes\":[]}";
      if (field == "source") payload = payload.Replace("source.card-order2", @"C:\Sensitive\__HOSTILE_PASSWORD__=secret");
      if (field == "institution") payload = payload.Replace("institution.0123456789abcdef", "institution.__HOSTILE_PASSWORD__-secret");
      if (field == "date") payload = payload.Replace("2026-08-01", "2026-8-1");
      if (field == "state") payload = payload.Replace("\"state\":\"healthy\"", "\"state\":\"__HOSTILE_PASSWORD__=secret\"");
      if (field == "version") payload = payload.Replace("\"tool_expiry_state\"", "\"tool_version\":\"file://C:/Sensitive\",\"tool_expiry_state\"");
      if (field == "expiry") payload = payload.Replace("\"tool_expiry_state\":\"healthy\"", "\"tool_expiry_state\":\"secret\"");
      if (field == "alerts") payload = payload.Replace("\"alert_codes\":[]", "\"alert_codes\":[\"__HOSTILE_PASSWORD__=SECRET\"]");
      if (field == "counter") payload = payload.Replace("\"consecutive_transient_failures\":0", "\"consecutive_transient_failures\":-1");
      Console.WriteLine(payload); return 0;
    }
    if (scenario == "valid_operational_events" || scenario == "opaque_operational_events") {
      Console.WriteLine("{\"event\":\"SMARTBI_EXTRACTION\",\"run_id\":\"01K6MN9Q000000000000000000\",\"source_alias\":\"source.card-order2\",\"institution_alias\":\"institution.0123456789abcdef\",\"business_date\":\"2026-08-01\",\"state\":\"succeeded\",\"stage\":\"raw_package\",\"attempt\":1,\"duration_ms\":2,\"raw_row_count\":1,\"parsed_row_count\":1}");
      Console.WriteLine("{\"event\":\"SMARTBI_HEALTH\",\"run_id\":\"01K6MN9Q000000000000000000\",\"source_alias\":\"source.card-order2\",\"institution_alias\":\"institution.0123456789abcdef\",\"business_date\":\"2026-08-01\",\"state\":\"healthy\",\"tool_version\":\"1.0.0\",\"tool_expiry_state\":\"healthy\",\"credential_expiry_state\":\"healthy\",\"disk_status\":\"healthy\",\"consecutive_transient_failures\":0,\"alert_codes\":[]}");
      if (scenario == "opaque_operational_events") {
        Console.WriteLine("{\"event\":\"SMARTBI_EXTRACTION\",\"run_id\":\"01K6MN9Q000000000000000000\",\"source_alias\":\"source.card-order2\",\"institution_alias\":\"institution.0123456789abcdef\",\"business_date\":\"2026-08-01\",\"state\":\"succeeded\",\"stage\":\"raw_package\",\"attempt\":1,\"duration_ms\":2,\"tool_version\":\"future release 2077+vendor\",\"capability_profile_id\":\"smartbi-native-query-v1\",\"capability_profile_sha256\":\"" + new string('4',64) + "\"}");
        Console.WriteLine("{\"event\":\"SMARTBI_HEALTH\",\"run_id\":\"01K6MN9Q000000000000000000\",\"source_alias\":\"source.card-order2\",\"institution_alias\":\"institution.0123456789abcdef\",\"business_date\":\"2026-08-01\",\"state\":\"healthy\",\"tool_version\":\"future release 2077+vendor\",\"tool_expiry_state\":\"healthy\",\"credential_expiry_state\":\"healthy\",\"disk_status\":\"healthy\",\"consecutive_transient_failures\":0,\"alert_codes\":[],\"capability_profile_id\":\"smartbi-native-query-v1\",\"capability_profile_sha256\":\"" + new string('4',64) + "\"}");
      }
      return 0;
    }
    if (scenario == "malformed") { Console.WriteLine("not-json C:\\Sensitive"); return 0; }
    if (scenario == "unknown_exit") { return 73; }
    if (scenario == "negative_exit") { return -1; }
    if (scenario == "environment_allowlist") {
      string required = Environment.GetEnvironmentVariable("CARDBI_MYSQL_COLLECTOR_PASSWORD") ?? "";
      string unrelated = Environment.GetEnvironmentVariable("CARDBI_MYSQL_MIGRATION_PASSWORD") ?? "";
      string arbitrary = Environment.GetEnvironmentVariable("CARDBI_UNRELATED_SECRET") ?? "";
      if (required != "collector-synthetic" || unrelated != "" || arbitrary != "") return 73;
    }
    if (scenario == "environment_separation") {
      string smartbi = Environment.GetEnvironmentVariable("CARDBI_SMARTBI_ACCOUNT_KEY") ?? "";
      string database = Environment.GetEnvironmentVariable("CARDBI_MYSQL_COLLECTOR_PASSWORD") ?? "";
      if (smartbi != "synthetic-account" || database != "collector-synthetic") return 73;
    }
    if (scenario == "current_configuration") {
      foreach (string name in new [] {"CAPABILITY_PROFILE", "CAPABILITY_PROFILE_SHA256", "PROFILE_MODE", "PROFILE_ROOT", "ACCOUNT_KEY"}) {
        if (String.IsNullOrEmpty(Environment.GetEnvironmentVariable("CARDBI_SMARTBI_" + name))) return 73;
      }
      foreach (string name in new [] {"USERNAME", "PASSWORD", "SERVER_URL", "TOOL_VERSION"}) {
        if (Environment.GetEnvironmentVariable("CARDBI_SMARTBI_" + name) != null) return 73;
      }
    }
    Console.WriteLine("{\"event\":\"PACKAGE_READY\",\"run_id\":\"run-0123456789abcdef0123456789abcdef\",\"row_count\":1}");
    return 0;
  }
}
""".replace("__HOSTILE_PASSWORD__", "pass" + "word"),
        encoding="utf-8",
    )
    command = (
        "$source=Get-Content -Raw -LiteralPath $env:CARDBI_TEST_CS;"
        "Add-Type -TypeDefinition $source -OutputAssembly $env:CARDBI_TEST_EXE "
        "-OutputType ConsoleApplication"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        env={**os.environ, "CARDBI_TEST_CS": str(source), "CARDBI_TEST_EXE": str(executable)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return executable


def _run(
    tmp_path: Path,
    fake: Path,
    scenario: str,
    *extra: str,
    digest_override: str | None = None,
    junction_variable: str | None = None,
) -> tuple[int, str]:
    logs = tmp_path / "logs"
    temporary = tmp_path / "temporary"
    raw = tmp_path / "raw"
    staging = tmp_path / "staging"
    distribution = tmp_path / "venv" / "Lib" / "site-packages"
    logs.mkdir()
    temporary.mkdir()
    raw.mkdir()
    staging.mkdir()
    distribution.mkdir(parents=True)
    cli = tmp_path / "smartbiaic.exe"
    cli.write_bytes(b"approved synthetic cli artifact")
    digest = hashlib.sha256(cli.read_bytes()).hexdigest()
    environment = {
        **os.environ,
        "CARDBI_SMARTBI_NODE_ID": scenario,
        "CARDBI_SMARTBI_PASSWORD": SYNTHETIC_CREDENTIAL,
        "CARDBI_SMARTBI_USERNAME": "obsolete-synthetic",
        "CARDBI_SMARTBI_SERVER_URL": "https://synthetic.invalid",
        "CARDBI_SMARTBI_TOOL_VERSION": "obsolete-synthetic",
        "CARDBI_SMARTBI_CAPABILITY_PROFILE": str(tmp_path / "capability.json"),
        "CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256": "4" * 64,
        "CARDBI_SMARTBI_PROFILE_MODE": "managed-service",
        "CARDBI_SMARTBI_PROFILE_ROOT": str(tmp_path / "profile"),
        "CARDBI_SMARTBI_ACCOUNT_KEY": "synthetic-account",
        "CARDBI_LOG_ROOT": str(logs),
        "CARDBI_SMARTBI_TEMP_ROOT": str(temporary),
        "CARDBI_SMARTBI_RAW_ROOT": str(raw),
        "CARDBI_SMARTBI_STAGING_ROOT": str(staging),
        "CARDBI_DISTRIBUTION_ROOT": str(distribution),
        "CARDBI_APPROVED_VERSION": "0.1.0",
        "CARDBI_SMARTBI_EXECUTABLE": str(cli),
        "CARDBI_SMARTBI_EXECUTABLE_SHA256": digest_override or digest,
        "CARDBI_MYSQL_COLLECTOR_PASSWORD": SYNTHETIC_CREDENTIAL_2,
        "CARDBI_MYSQL_MIGRATION_PASSWORD": SYNTHETIC_CREDENTIAL_3,
        "CARDBI_UNRELATED_SECRET": SYNTHETIC_CREDENTIAL_4,
        "PYTHONPATH": r"C:\Sensitive\personal\module",
        "PYTHONVERBOSE": "1",
    }
    junction_target = None
    marker = None
    acl_before = None
    if junction_variable is not None:
        junction_target = tmp_path / "junction-target"
        junction_target.mkdir()
        marker = junction_target / "marker.txt"
        marker.write_text("unchanged", encoding="utf-8")
        linked = Path(environment[junction_variable])
        linked.rmdir()
        created = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(linked), str(junction_target)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert created.returncode == 0
        acl_before = subprocess.run(
            ["icacls.exe", str(junction_target)], capture_output=True, check=False
        ).stdout
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(RUNNER),
            "-SourceAlias",
            "card_order2.v1",
            "-Institution",
            "fixture",
            "-BusinessDate",
            "2026-08-01",
            "-PythonPath",
            str(fake),
            "-MaximumRuntimeSeconds",
            "1" if scenario in {"timeout", "version_timeout", "import_timeout"} else "5",
            *extra,
        ],
        capture_output=True,
        text=True,
        env=environment,
        timeout=20,
        check=False,
    )
    retained = "\n".join(path.read_text(encoding="utf-8") for path in logs.glob("*.jsonl"))
    assert "Sensitive" not in retained
    if junction_variable is None:
        assert not any(temporary.iterdir())
    else:
        assert marker is not None and marker.read_text(encoding="utf-8") == "unchanged"
        assert junction_target is not None and sorted(
            p.name for p in junction_target.iterdir()
        ) == ["marker.txt"]
        assert (
            subprocess.run(
                ["icacls.exe", str(junction_target)], capture_output=True, check=False
            ).stdout
            == acl_before
        )
    return completed.returncode, retained


def test_approved_wheel_origin_and_cli_hash_allow_preflight_and_extraction(
    tmp_path: Path, fake_executable: Path
) -> None:
    code, retained = _run(tmp_path, fake_executable, "success")
    assert code == 0
    assert json.loads(retained)["event"] == "PACKAGE_READY"


def test_wrapper_forwards_only_closed_collector_environment_allowlist(
    tmp_path: Path, fake_executable: Path
) -> None:
    code, retained = _run(tmp_path, fake_executable, "environment_allowlist")
    assert code == 0
    assert json.loads(retained)["event"] == "PACKAGE_READY"


def test_wrapper_forwards_current_configuration_without_obsolete_credentials(
    tmp_path: Path, fake_executable: Path
) -> None:
    code, retained = _run(tmp_path, fake_executable, "current_configuration")
    assert code == 0
    assert json.loads(retained)["event"] == "PACKAGE_READY"


def test_wrapper_retains_opaque_version_and_capability_events(
    tmp_path: Path, fake_executable: Path
) -> None:
    code, retained = _run(tmp_path, fake_executable, "opaque_operational_events")
    assert code == 0
    events = [json.loads(line) for line in retained.splitlines()][-2:]
    assert [event["event"] for event in events] == ["SMARTBI_EXTRACTION", "SMARTBI_HEALTH"]
    for event in events:
        assert event["tool_version"] == "future release 2077+vendor"
        assert event["capability_profile_id"] == "smartbi-native-query-v1"
        assert event["capability_profile_sha256"] == "4" * 64


def test_preflight_is_secret_free_and_only_extraction_receives_collector_secrets(
    tmp_path: Path, fake_executable: Path
) -> None:
    code, retained = _run(tmp_path, fake_executable, "environment_separation")
    assert code == 0
    assert json.loads(retained)["event"] == "PACKAGE_READY"


def test_exact_production_operational_event_schemas_are_retained(
    tmp_path: Path, fake_executable: Path
) -> None:
    code, retained = _run(tmp_path, fake_executable, "valid_operational_events")
    assert code == 0
    assert [json.loads(line)["event"] for line in retained.splitlines()] == [
        "SMARTBI_EXTRACTION",
        "SMARTBI_HEALTH",
    ]


def test_wrong_distribution_origin_fails_safely(tmp_path: Path, fake_executable: Path) -> None:
    code, retained = _run(tmp_path, fake_executable, "wrong_origin")
    assert code == 30
    assert "PYTHON_ORIGIN_INVALID" in retained


@pytest.mark.parametrize(
    ("scenario", "expected", "safe_code"),
    [
        ("wrong_python_version", 30, "PYTHON_VERSION_UNSUPPORTED"),
        ("version_timeout", 50, "PYTHON_PREFLIGHT_TIMEOUT"),
        ("version_oversized", 30, "PYTHON_VERSION_OUTPUT_LIMIT"),
        ("wrong_cardbi_version", 30, "PYTHON_ORIGIN_INVALID"),
        ("import_timeout", 50, "PYTHON_PREFLIGHT_TIMEOUT"),
        ("import_oversized", 30, "PYTHON_ORIGIN_INVALID"),
    ],
)
def test_preflight_child_failure_matrix(
    tmp_path: Path,
    fake_executable: Path,
    scenario: str,
    expected: int,
    safe_code: str,
) -> None:
    code, retained = _run(tmp_path, fake_executable, scenario, "-PreflightOnly")
    assert code == expected
    assert safe_code in retained


def test_artifact_digest_mismatch_fails_before_any_child(
    tmp_path: Path, fake_executable: Path
) -> None:
    code, retained = _run(
        tmp_path,
        fake_executable,
        "success",
        "-PreflightOnly",
        digest_override="0" * 64,
    )
    assert code == 30
    assert "SMARTBI_ARTIFACT_INVALID" in retained


@pytest.mark.parametrize(
    ("scenario", "expected", "safe_code"),
    [
        ("timeout", 50, "WRAPPER_TIMEOUT"),
        ("oversized", 40, "CHILD_OUTPUT_LIMIT"),
        ("stderr_only", 30, "CHILD_STDERR_DISCARDED"),
        ("stderr_success", 40, "CHILD_STDERR_DISCARDED"),
        ("empty_known_failure", 20, "CHILD_NO_SAFE_OUTPUT"),
        ("unsafe_stdout", 40, "UNSAFE_CHILD_OUTPUT"),
        ("malformed", 40, "UNSAFE_CHILD_OUTPUT"),
        ("unknown_exit", 40, "UNEXPECTED_CHILD_EXIT"),
        ("negative_exit", 40, "UNEXPECTED_CHILD_EXIT"),
    ],
)
def test_isolated_child_failure_matrix(
    tmp_path: Path,
    fake_executable: Path,
    scenario: str,
    expected: int,
    safe_code: str,
) -> None:
    code, retained = _run(tmp_path, fake_executable, scenario)
    assert code == expected
    assert safe_code in retained


@pytest.mark.parametrize(
    "scenario",
    [
        "hostile_event_source",
        "hostile_event_institution",
        "hostile_event_date",
        "hostile_event_state",
        "hostile_event_version",
        "hostile_event_expiry",
        "hostile_event_alerts",
        "hostile_event_counter",
    ],
)
def test_hostile_allowed_event_fields_retain_only_safe_wrapper_failure(
    tmp_path: Path, fake_executable: Path, scenario: str
) -> None:
    code, retained = _run(tmp_path, fake_executable, scenario)
    assert code == 40
    assert (
        retained.strip() == '{"event":"EXTRACTION_FAILED","safe_error_code":"UNSAFE_CHILD_OUTPUT"}'
    )


@pytest.mark.parametrize(
    "bad_path",
    [
        r"C:relative\python.exe",
        r"\root-relative\python.exe",
        r"\\?\C:\device\python.exe",
        r"\\server\share\python.exe",
    ],
)
def test_noncanonical_or_nonlocal_python_paths_fail_closed(tmp_path: Path, bad_path: str) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(RUNNER),
            "-SourceAlias",
            "card_order2.v1",
            "-Institution",
            "fixture",
            "-BusinessDate",
            "2026-08-01",
            "-PythonPath",
            bad_path,
        ],
        env={**os.environ, "CARDBI_LOG_ROOT": str(logs)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 30


@pytest.mark.parametrize(
    "variable",
    [
        "CARDBI_LOG_ROOT",
        "CARDBI_SMARTBI_RAW_ROOT",
        "CARDBI_SMARTBI_STAGING_ROOT",
        "CARDBI_SMARTBI_TEMP_ROOT",
        "CARDBI_DISTRIBUTION_ROOT",
    ],
)
def test_wrapper_rejects_junction_root_without_target_or_acl_mutation(
    tmp_path: Path, fake_executable: Path, variable: str
) -> None:
    code, retained = _run(
        tmp_path,
        fake_executable,
        "success",
        "-PreflightOnly",
        junction_variable=variable,
    )
    assert code == 30
    assert retained == ""
