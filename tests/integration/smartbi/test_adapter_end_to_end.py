from __future__ import annotations

import hashlib
import json
import runpy
import subprocess
import sys

import pytest

from cardbi.connector import ExtractionStatus
from cardbi.persistence.models import CommitDisposition

from .harness import AdapterHarness


def test_fake_scenario_parser_rejects_str_subclass_without_invoking_it(
    adapter_harness: AdapterHarness,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[str] = []

    class HostileString(str):
        def __hash__(self) -> int:
            calls.append("hash")
            raise AssertionError

        def __str__(self) -> str:
            calls.append("str")
            raise AssertionError

        def __repr__(self) -> str:
            calls.append("repr")
            raise AssertionError

    parse_scenario = runpy.run_path(str(adapter_harness.fake_cli))["_scenario"]

    with pytest.raises(SystemExit) as raised:
        parse_scenario(HostileString("valid"))

    assert raised.value.code == 2
    assert capsys.readouterr().err.splitlines() == ["FAKE_SCENARIO_REJECTED"]
    assert calls == []


@pytest.mark.parametrize(
    "scenario",
    (
        "typo_valid",
        "valid\np" + "assword=DO-NOT-STORE",
        "p" + "assword=DO-NOT-STORE",
        "valid\x1b[31m",
    ),
    ids=("unknown", "control", "secret-shaped", "terminal-control"),
)
def test_fake_cli_rejects_noncanonical_scenario_before_any_mutation(
    adapter_harness: AdapterHarness,
    scenario: str,
) -> None:
    home = (
        adapter_harness.root / f"scenario-home-{hashlib.sha256(scenario.encode()).hexdigest()[:8]}"
    )
    profile = home / ".smartbiaic"
    profile.mkdir(parents=True)
    config = profile / "config.json"
    config.write_bytes(b"synthetic-opaque-encrypted-provisioning")
    config_before = config.read_bytes()
    output = home / "must-not-exist.csv"
    counter = home / "must-not-exist.counter"
    audit = home / "must-not-exist.audit.jsonl"
    child_pids = home / "must-not-exist.child-pids"
    argv = (
        sys.executable,
        str(adapter_harness.fake_cli),
        "businessView",
        "query",
        "--id",
        "Iff80808101836a1f6a1fe2e5018383a6702c4dc0",
        "--param",
        "刷卡机构编号=101590000109",
        "--param",
        "card_trade_time_s=2026-08-01",
        "--param",
        "card_trade_time_e=2026-08-01",
        "--output",
        str(output),
        "--account-key",
        "synthetic-private-account",
        "--limit",
        "0",
        "--fake-scenario",
        scenario,
        "--fake-counter",
        str(counter),
        "--fake-child-pid",
        str(child_pids),
        "--fake-audit",
        str(audit),
        "--fake-output-root",
        str(home),
    )

    completed = subprocess.run(
        argv,
        cwd=home,
        env={"HOME": str(home), "USERPROFILE": str(home)},
        capture_output=True,
        check=False,
        timeout=5,
    )

    assert completed.returncode == 2
    assert completed.stdout == b""
    assert completed.stderr.splitlines() == [b"FAKE_SCENARIO_REJECTED"]
    assert config.read_bytes() == config_before
    assert not output.exists()
    assert not counter.exists()
    assert not audit.exists()
    assert not child_pids.exists()
    assert tuple(home.glob("counter-*")) == ()
    assert not (home / "must-not-exist.counter.lock").exists()


def test_external_invocation_counter_is_atomic_across_processes(
    adapter_harness: AdapterHarness,
) -> None:
    workers = 32
    code = (
        "from pathlib import Path; import runpy,sys; "
        "runpy.run_path(sys.argv[1])['_increment_counter'](Path(sys.argv[2]))"
    )
    processes = tuple(
        subprocess.Popen(
            (
                sys.executable,
                "-c",
                code,
                str(adapter_harness.fake_cli),
                str(adapter_harness.counter),
            )
        )
        for _ in range(workers)
    )
    for process in processes:
        assert process.wait(timeout=20) == 0
    assert adapter_harness.counter.read_text(encoding="ascii") == str(workers)


@pytest.mark.parametrize(
    "scenario,encoding",
    [
        ("valid", "utf-8"),
        ("utf8_bom", "utf-8-sig"),
        ("gb18030_only", "gb18030"),
    ],
)
def test_valid_export_crosses_every_real_boundary(
    adapter_harness: AdapterHarness,
    scenario: str,
    encoding: str,
) -> None:
    before = adapter_harness.profile_config.read_bytes()
    execution = adapter_harness.extract(scenario, run_id=f"e2e-{scenario}")
    assert execution.result.status is ExtractionStatus.PACKAGED
    assert execution.result.raw_row_count == 1
    assert execution.invocations == 1
    verified, ingestion, committed = adapter_harness.verify_ingest_commit(execution)
    assert verified.parsed_row_count == 1
    package = adapter_harness.raw / execution.result.package_directory
    evidence = json.loads((package / "source-evidence.json").read_text(encoding="utf-8"))
    assert evidence["schema_version"] == 2
    assert evidence["encoding"] == encoding
    assert evidence["reported_version"] == "future-synthetic-2099.1"
    assert evidence["executable_sha256"] == adapter_harness._settings.executable_sha256
    assert evidence["capability_profile_sha256"] == adapter_harness.capability.sha256
    assert adapter_harness.profile_config.read_bytes() == before
    assert execution.profile_directories == ()
    assert ingestion.classification.accepted_count == 1
    assert committed.disposition is CommitDisposition.COMMITTED
    adapter_harness.assert_safe_events(execution)
    adapter_harness.assert_invocation_audit(1, scenario)
    snapshot = adapter_harness.ledger_snapshot(execution)
    assert snapshot["unit"]["status"] == "packaged"
    assert [row["status"] for row in snapshot["attempts"]] == ["extracted"]
    assert [row["source_attempt"] for row in snapshot["attempts"]] == [1]
    assert [row["retry_ordinal"] for row in snapshot["attempts"]] == [1]
    assert [row["attempt_kind"] for row in snapshot["attempts"]] == ["source"]
    assert [row["orphan_state"] for row in snapshot["attempts"]] == ["reclaimed"]
    assert len(snapshot["packages"]) == 1
    assert snapshot["packages"][0]["confirmed_at_utc"] is not None
    assert (
        snapshot["checkpoint"]["confirmed_business_date"]
        == execution.request.batch_identity.business_date
    )
    assert snapshot["claimable_orphans"] == 0
    assert snapshot["recovery_work"] == 0


def test_zero_rows_is_a_complete_real_package(adapter_harness: AdapterHarness) -> None:
    execution = adapter_harness.extract("zero_rows", run_id="e2e-zero")
    assert execution.result.status is ExtractionStatus.PACKAGED
    assert execution.result.raw_row_count == 0
    verified, ingestion, _ = adapter_harness.verify_ingest_commit(execution)
    assert verified.manifest.status == "zero_rows"
    assert ingestion.classification.accepted_count == 0


def test_gb18030_only_source_is_canonical_utf8(adapter_harness: AdapterHarness) -> None:
    execution = adapter_harness.extract("gb18030_only", run_id="e2e-gb18030")
    verified, ingestion, _ = adapter_harness.verify_ingest_commit(execution)
    assert "合成机构·仅离线" in verified.paths.data.read_text(encoding="utf-8")
    assert ingestion.classification.accepted_count == 1


def test_fixture_path_is_the_only_allowed_executable(adapter_harness: AdapterHarness) -> None:
    assert adapter_harness.fake_cli.parts[-3:] == (
        "tests",
        "fixtures",
        "fake_smartbi_cli.py",
    )
    adapter_harness.assert_no_real_invocation()
