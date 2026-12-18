"""Offline subprocess contract checks; intentionally require no database fixture."""

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cardbi.connector.smartbi.command import build_card_order2_managed_command
from cardbi.connector.smartbi.encoding import canonicalize_smartbi_csv
from cardbi.connector.smartbi.native_result import (
    NormalizedExtractionResult,
    normalize_native_result,
)
from cardbi.connector.smartbi.package import RawPackagePublisher, SafeExtractorMetadata
from cardbi.connector.smartbi.result import SafeExtractionFailure
from cardbi.contracts.card_order2 import CARD_ORDER2_COLUMNS
from cardbi.ingestion.raw_verifier import verify_raw_package

from .harness import AdapterHarness


SYNTHETIC_CREDENTIAL = "DO-NOT-LEAK"


@dataclass
class FakeInvocation:
    home: Path
    output: Path
    counter: Path
    audit: Path
    argv: list[str]

    def run(self) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            self.argv,
            cwd=self.home,
            env={**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home)},
            capture_output=True,
            check=False,
            timeout=10,
        )


@pytest.fixture
def invocation(tmp_path: Path) -> FakeInvocation:
    home = tmp_path / "existing-profile"
    profile = home / ".smartbiaic"
    profile.mkdir(parents=True)
    (profile / "config.json").write_bytes(b"synthetic-opaque-encrypted-provisioning")
    staging = tmp_path / "staging"
    staging.mkdir()
    output, counter, audit = staging / "export.csv", tmp_path / "counter", tmp_path / "audit"
    cli = Path(__file__).resolve().parents[2] / "fixtures" / "fake_smartbi_cli.py"
    return FakeInvocation(
        home,
        output,
        counter,
        audit,
        [
            sys.executable,
            str(cli),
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
            "valid",
            "--fake-counter",
            str(counter),
            "--fake-audit",
            str(audit),
            "--fake-output-root",
            str(staging),
        ],
    )


@pytest.mark.parametrize(
    "scenario,encoding",
    [
        ("valid", "utf-8"),
        ("utf8_bom", "utf-8-sig"),
        ("gb18030_only", "gb18030"),
        ("zero_rows", "utf-8"),
    ],
)
def test_native_full_export_and_original_encoding(invocation, scenario, encoding):
    invocation.argv[invocation.argv.index("--fake-scenario") + 1] = scenario
    result = invocation.run()
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.decode("utf-8", errors="strict"))
    count = 0 if scenario == "zero_rows" else 1
    assert payload == {
        "ok": True,
        "data": {"outputPath": str(invocation.output), "rowCount": count},
        "meta": {"totalRows": count},
    }
    raw = invocation.output.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") == (scenario == "utf8_bom")
    assert raw.decode(encoding, errors="strict").startswith("交易时间,系统流水号,")
    assert invocation.counter.read_text() == "1"


@pytest.mark.parametrize(
    "attack",
    [
        "plaintext",
        "missing-profile",
        "personal-home",
        "missing-limit",
        "preview",
        "duplicate-limit",
        "account",
        "unknown",
        "institution",
        "date",
        "resource",
        "escape",
        "relative",
        "scenario",
    ],
)
def test_rejected_contract_has_no_source_effect(invocation, attack):
    argv = invocation.argv
    if attack == "plaintext":
        (invocation.home / ".smartbiaic" / "config.json").write_text(
            '{"users":{"default":{"username":"u","password":"p"}}}'
        )
    elif attack == "missing-profile":
        (invocation.home / ".smartbiaic" / "config.json").unlink()
    elif attack == "personal-home":
        invocation.home = invocation.home.parent / "personal" / ".smartbiaic"
        profile = invocation.home / ".smartbiaic"
        profile.mkdir(parents=True)
        (profile / "config.json").write_bytes(b"synthetic-opaque-encrypted-provisioning")
    elif attack == "missing-limit":
        index = argv.index("--limit")
        del argv[index : index + 2]
    elif attack in {"preview", "account", "escape", "relative", "scenario", "resource"}:
        flag, value = {
            "preview": ("--limit", "10"),
            "account": ("--account-key", "wrong-account"),
            "escape": ("--output", str(invocation.home / "escape.csv")),
            "relative": ("--output", "relative.csv"),
            "scenario": ("--fake-scenario", f"invalid\npassword={SYNTHETIC_CREDENTIAL}"),
            "resource": ("--id", "wrong-resource"),
        }[attack]
        argv[argv.index(flag) + 1] = value
    elif attack == "duplicate-limit":
        argv.extend(["--limit", "0"])
    elif attack == "unknown":
        argv.extend(["--password", "must-not-echo"])
    elif attack == "institution":
        argv[argv.index("刷卡机构编号=101590000109")] = "刷卡机构编号=other"
    elif attack == "date":
        argv[argv.index("card_trade_time_s=2026-08-01")] = "card_trade_time_s=2026-02-30"
        argv[argv.index("card_trade_time_e=2026-08-01")] = "card_trade_time_e=2026-02-30"
    result = invocation.run()
    assert result.returncode == 2
    assert result.stdout == b""
    assert result.stderr.startswith(b"FAKE_") and len(result.stderr.splitlines()) == 1
    assert b"DO-NOT-LEAK" not in result.stderr
    assert not invocation.output.exists()
    assert not invocation.counter.exists()
    assert not invocation.audit.exists()
    assert not invocation.counter.with_name(invocation.counter.name + ".launches").exists()


def test_first_p0_institution_is_supported_as_one_explicit_unit(invocation):
    index = invocation.argv.index("刷卡机构编号=101590000109")
    invocation.argv[index] = "刷卡机构编号=100570000001"
    result = invocation.run()
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["meta"]["totalRows"] == 1
    assert ",100570000001," in invocation.output.read_text(encoding="utf-8")
    assert invocation.counter.read_text() == "1"


def test_duplicate_output_cannot_launch_again(invocation):
    assert invocation.run().returncode == 0
    before = invocation.output.read_bytes()
    assert invocation.run().returncode == 2
    assert invocation.counter.read_text() == "1"
    assert invocation.output.read_bytes() == before


def test_concurrent_duplicate_output_has_one_source_effect(invocation):
    # The adapter reserves an empty output before launch; two children must not
    # both pass a mere exists/nonempty check against that reservation.
    invocation.output.touch()
    environment = {**os.environ, "HOME": str(invocation.home), "USERPROFILE": str(invocation.home)}
    processes = [
        subprocess.Popen(
            invocation.argv,
            cwd=invocation.home,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(2)
    ]
    try:
        for process in processes:
            process.communicate(timeout=10)
        assert sorted(process.returncode for process in processes) == [0, 2]
        assert invocation.counter.read_text() == "1"
        assert len(invocation.audit.read_text().splitlines()) == 1
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize(
    "scenario,encoding,count",
    [
        ("valid", "utf-8", 1),
        ("utf8_bom", "utf-8-sig", 1),
        ("gb18030_only", "gb18030", 1),
        ("zero_rows", "utf-8", 0),
    ],
)
def test_real_runner_normalizer_and_v2_publisher_without_database(
    tmp_path, scenario, encoding, count
):
    # No ledger substitute: exercise only the filesystem/process/package boundaries.
    harness = AdapterHarness(tmp_path, None)
    harness._scenario = scenario
    request = harness._request(f"offline-{scenario}")
    binding = harness._profile_binding()
    artifact = harness._artifact_inspector().inspect()
    source = harness.staging / "source.csv"
    before = harness.profile_config.read_bytes()
    with binding.hold():
        command = build_card_order2_managed_command(request, harness._settings, source, binding)
        process = harness._runner(binding).run(command, 5)
    normalized = normalize_native_result(
        process,
        request.batch_identity,
        source,
        artifact=artifact,
        tool_expires_at=harness._settings.tool_expires_at,
        credential_expires_at=harness._settings.credential_expires_at,
        result_contract="native-ok-data-meta-v1",
        now=datetime(2026, 10, 6, tzinfo=UTC),
    )
    assert isinstance(normalized, NormalizedExtractionResult), repr(normalized)
    assert normalized.returned_rows == normalized.total_rows == count
    original = source.read_bytes()
    now = datetime(2026, 10, 6, tzinfo=UTC)
    with canonicalize_smartbi_csv(
        source,
        CARD_ORDER2_COLUMNS,
        normalized.total_rows,
        private_candidate_root=harness.staging,
    ) as evidence:
        evidence.validate_source_unit(request.batch_identity)
        package = RawPackagePublisher(
            staging_root=harness.staging,
            raw_root=harness.raw,
            max_data_bytes=1_000_000,
        ).publish(
            request,
            normalized,
            evidence,
            SafeExtractorMetadata(
                "card_order2.v1",
                "smartbi_cli",
                "synthetic-v2",
                "test-node",
                "confidential",
                encoding,
                now,
                now,
            ),
            artifact=artifact,
            capability=harness.capability,
        )
    root = harness.raw / package.relative_directory
    verified = verify_raw_package(root, 1, 1_000_000)
    assert verified.parsed_row_count == count
    assert verified.manifest.source_tool_version == "future-synthetic-2099.1"
    assert not verified.paths.data.read_bytes().startswith(b"\xef\xbb\xbf")
    verified.paths.data.read_bytes().decode("utf-8", errors="strict")
    assert (root / "source-export.csv").read_bytes() == original
    sidecar = json.loads((root / "source-evidence.json").read_text(encoding="utf-8"))
    assert sidecar["schema_version"] == 2
    assert sidecar["encoding"] == encoding
    assert sidecar["sha256"] == hashlib.sha256(original).hexdigest()
    assert sidecar["executable_sha256"] == harness._settings.executable_sha256
    assert sidecar["capability_profile_sha256"] == harness.capability.sha256
    assert harness.profile_config.read_bytes() == before
    assert not tuple(harness.temporary.rglob(".smartbiaic"))
    assert harness._invocations() == 1
    harness.assert_invocation_audit(1, scenario)


@pytest.mark.parametrize(
    "scenario,code",
    [
        ("row_count_mismatch", "SMARTBI_ROW_COUNT_MISMATCH"),
        ("malformed_result_json", "SMARTBI_MALFORMED_RESULT"),
        ("expired_tool", "SMARTBI_TOOL_HEALTH_INVALID"),
    ],
)
def test_native_result_failure_never_publishes(tmp_path, scenario, code):
    harness = AdapterHarness(tmp_path, None)
    harness._scenario = scenario
    request = harness._request("offline-rejected")
    binding = harness._profile_binding()
    source = harness.staging / "source.csv"
    with binding.hold():
        command = build_card_order2_managed_command(request, harness._settings, source, binding)
        process = harness._runner(binding).run(command, 5)
    result = normalize_native_result(
        process,
        request.batch_identity,
        source,
        artifact=harness._artifact_inspector().inspect(),
        tool_expires_at=harness._settings.tool_expires_at,
        credential_expires_at=harness._settings.credential_expires_at,
        result_contract="native-ok-data-meta-v1",
        now=datetime(2026, 10, 6, tzinfo=UTC),
    )
    assert isinstance(result, SafeExtractionFailure)
    assert result.code == code
    assert not result.retryable
    assert harness._invocations() == 1
    assert not tuple(harness.raw.rglob("COMPLETE"))


@pytest.mark.parametrize("drift", ["executable", "capability", "profile"])
def test_approved_binding_drift_is_rejected_without_source(tmp_path, drift):
    harness = AdapterHarness(tmp_path, None)
    if drift == "executable":
        from dataclasses import replace

        harness._settings = replace(harness._settings, executable_sha256="0" * 64)
    elif drift == "capability":
        harness.capability_path.write_bytes(b"{}")
    else:
        harness.profile_config.unlink()
    with pytest.raises(ValueError):
        harness._artifact_inspector().inspect()
        with harness._profile_binding().hold():
            pass
    assert harness._invocations() == 0
    assert not tuple(harness.raw.rglob("COMPLETE"))


def test_external_counter_remains_atomic_across_independent_processes(invocation):
    code = (
        "from pathlib import Path; import runpy,sys; "
        "runpy.run_path(sys.argv[1])['_increment_counter'](Path(sys.argv[2]))"
    )
    workers = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                code,
                invocation.argv[1],
                str(invocation.counter),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(32)
    ]
    try:
        for worker in workers:
            stdout, stderr = worker.communicate(timeout=20)
            assert worker.returncode == 0, stderr
            assert stdout == b""
        assert invocation.counter.read_text() == "32"
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=5)


def test_p0_fixture_constructs_native_extractor_with_one_attempt_without_database(tmp_path):
    from sqlalchemy import URL, create_engine
    from tests.integration.p0.conftest import P0RecoveryHarness

    # Constructing an Engine is lazy; the invalid port must never be contacted.
    engine = create_engine(
        URL.create(
            "mysql+pymysql",
            username="synthetic",
            host="127.0.0.1",
            port=1,
            database="offline",
        )
    )
    try:
        harness = P0RecoveryHarness(tmp_path, engine)
        extractor = harness.extractor()
        assert extractor.max_source_attempts == 1
        assert harness.managed_binding.capability_profile_sha256 == harness.capability.sha256
        assert harness.managed_binding.profile_mode == "managed-service"
        assert harness._artifact_inspector().inspect().reported_version == "future-synthetic-2099.1"
        assert harness._invocations() == 0
        assert harness.children == []
    finally:
        engine.dispose()


def test_ledger_native_fixture_passes_real_normalization_and_source_security(tmp_path):
    from cardbi.contracts import BatchIdentity
    from datetime import date
    from tests.integration.mysql.test_extraction_ledger import (
        NOW,
        _native_inspector,
        _native_process,
        _native_profile,
        _native_settings,
    )

    roots = {name: tmp_path / name for name in ("raw", "staging", "temp")}
    for path in roots.values():
        path.mkdir()
    settings = _native_settings(tmp_path, roots)
    batch = BatchIdentity("card_order2.v1", "guard-00", date(2026, 9, 23))
    output = roots["staging"] / "source.csv"
    process = _native_process(output, batch)
    artifact = _native_inspector(settings).inspect()
    with _native_profile(settings).hold():
        result = normalize_native_result(
            process,
            batch,
            output,
            artifact=artifact,
            tool_expires_at=settings.tool_expires_at,
            credential_expires_at=settings.credential_expires_at,
            result_contract="native-ok-data-meta-v1",
            now=NOW,
        )
    assert isinstance(result, NormalizedExtractionResult)
    with canonicalize_smartbi_csv(
        output,
        CARD_ORDER2_COLUMNS,
        result.total_rows,
        private_candidate_root=roots["staging"],
    ) as evidence:
        evidence.validate_source_unit(batch)
        assert evidence.source_encoding == "utf-8"
    assert not tuple(roots["raw"].rglob("COMPLETE"))
