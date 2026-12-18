"""Offline RAW boundaries and deferred fresh-interpreter import isolation."""

import csv
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
import subprocess
import sys

import pytest

from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS, CARD_ORDER2_COLUMN_INDEX
from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.ingestion import P0IngestionService, P0InputIntegrityError, P0InputStatus
from cardbi.p0.repository import P0CampaignConflictError, P0EvidenceState, P0UnitEvidence
from cardbi.persistence.models import (
    AttemptStatus,
    CommitDisposition,
    InputCommitResult,
    P0RawInputEvidence,
)
from cardbi.persistence.repository import CommitEvidence
from cardbi.persistence.service import InputCommitService


MANIFEST = build_round3_manifest()


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", 1),
        ("capability_profile_sha256", "7" * 64),
        ("executable_sha256", "8" * 64),
        ("reported_version", "other future release"),
    ],
)
def test_managed_input_binds_v2_source_evidence_to_durable_intent(tmp_path, field, value):
    from dataclasses import fields
    from cardbi.p0.repository import P0ManagedRawInputEvidence
    from cardbi.ingestion.raw_verifier import verify_raw_package, RawPackageVerificationError
    from tests.unit.p0.test_capability_binding import v2

    raw = _raw(tmp_path, [_row()])
    package = verify_raw_package(tmp_path / raw.relative_identity, 1, 1000000)
    bound = P0ManagedRawInputEvidence(
        **{f.name: getattr(raw, f.name) for f in fields(raw)},
        managed_binding=v2().binding,
        cli_artifact_sha256="a" * 64,
        cli_version="future release 2077+vendor",
    )
    payload = {
        "schema_version": 2,
        "file": "source-export.csv",
        "digest_file": "source-export.csv.sha256",
        "file_size": 1,
        "sha256": "b" * 64,
        "retention": "raw-package",
        "encoding": "utf-8",
        "encoding_contract": "exact-card-order2-header-detect-v1",
        "executable_sha256": "a" * 64,
        "reported_version": bound.cli_version,
        "capability_profile_id": "smartbi-native-query-v1",
        "capability_profile_sha256": "4" * 64,
    }
    sidecar = tmp_path / raw.relative_identity / "source-evidence.json"
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    P0IngestionService._validate_package(bound, package)
    payload[field] = value
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises((ValueError, RawPackageVerificationError)):
        P0IngestionService._validate_package(bound, package)


def _row(**updates):
    values = [""] * 29
    fields = {
        "交易时间": "2026/8/1 0:01",
        "系统流水号": "synthetic-trace-1",
        "机构编号": MANIFEST.units[0].batch_identity.institution_id,
        "机构名称": "Synthetic Institution",
        "商户币种": "PHP",
        "交易金额": "10.00",
        "交易状态": "成功",
        "卡号": "411111******1111",
        "3DS费用": "0.00",
        **updates,
    }
    for name, value in fields.items():
        values[CARD_ORDER2_COLUMN_INDEX[name]] = value
    return values


def _raw(root, rows, *, run_id="a" * 64, total=None, columns=CARD_ORDER2_COLUMNS):
    unit = MANIFEST.units[0]
    identity = unit.batch_identity
    relative = f"{unit.source_alias}/{identity.institution_id}/{identity.business_date}/{run_id}"
    directory = root / relative
    directory.mkdir(parents=True)
    with (directory / "data.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(columns)
        writer.writerows(rows)
    content = (directory / "data.csv").read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    manifest = {
        "contract_version": 1,
        "run_id": run_id,
        "source_resource_id": identity.source_resource_id,
        "source_name": "synthetic-card-order2",
        "institution_id": identity.institution_id,
        "business_date": identity.business_date.isoformat(),
        "extractor_type": "synthetic-test",
        "extractor_version": "1.0.0",
        "source_tool_version": "test-only",
        "started_at": "2026-08-02T01:00:00Z",
        "finished_at": "2026-08-02T01:01:00Z",
        "raw_row_count": len(rows),
        "data_file": "data.csv",
        "data_file_size": len(content),
        "data_file_sha256": digest,
        "columns": columns,
        "status": "success" if rows else "zero_rows",
        "safe_error_code": None,
        "attempt": 1,
        "source_node_id": "synthetic-node",
        "classification": "sensitive",
    }
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "cli-result.json").write_text(
        json.dumps({"rowCount": len(rows), "totalRows": len(rows) if total is None else total}),
        encoding="utf-8",
    )
    (directory / "data.csv.sha256").write_text(f"{digest}  data.csv\n", encoding="ascii")
    (directory / "COMPLETE").write_bytes(b"")
    return P0RawInputEvidence(
        campaign_id=MANIFEST.campaign_id,
        manifest_sha256=MANIFEST.manifest_sha256,
        ordinal=1,
        batch_identity=identity,
        source_alias=unit.source_alias,
        institution_alias="AUB",
        run_id=run_id,
        smartbi_unit_id=1,
        smartbi_attempt_id=1,
        smartbi_package_id=1,
        relative_identity=relative,
        raw_sha256=digest,
        cli_row_count=len(rows),
        cli_total_rows=len(rows),
        parsed_row_count=len(rows),
        manifest_raw_row_count=len(rows),
        input_version_id=None,
    )


def _commit_evidence(command, disposition=CommitDisposition.COMMITTED):
    candidate = command.candidate
    if candidate is None:
        disposition = CommitDisposition.REJECTED
    result = InputCommitResult(
        disposition,
        candidate.input_version_id if candidate else None,
        command.raw_count,
        command.parsed_count,
        command.accepted_count,
        command.duplicate_count,
        command.conflict_count,
        command.quarantined_count,
        command.batch_identity.business_date if candidate else None,
    )
    if candidate is None:
        return result, None
    ids = tuple(sorted(version.row_version_id for version in command.accepted_versions))
    return result, CommitEvidence(
        candidate.input_version_id,
        result,
        AttemptStatus.COMMITTED,
        AttemptStatus.COMMITTED,
        candidate.input_version_id,
        ids,
        ids,
        True,
        True,
        True,
    )


class _MemoryBoundary:
    """Only the durable I/O is substituted; parser, mapping and commit service are real."""

    def __init__(self, raw):
        self.raw = raw
        self.commands = []
        self.commits = {}
        self.attached = None
        self.inspected_tuples = []
        self.attachment_failure = None

    def rollback(self):
        pass

    def close(self):
        pass

    def resolve_raw_input(self, campaign_id, ordinal, expected_manifest_sha256):
        assert (campaign_id, ordinal, expected_manifest_sha256) == (
            MANIFEST.campaign_id,
            1,
            MANIFEST.manifest_sha256,
        )
        return self.raw

    def commit(self, command):
        self.commands.append(command)
        result, evidence = _commit_evidence(command)
        if evidence is not None:
            self.commits[evidence.input_version_id] = evidence
        return result

    def inspect_commit(self, input_version_id):
        return self.inspect_input_commit(input_version_id)

    def inspect_input_commit(self, input_version_id):
        return self.commits.get(
            input_version_id,
            CommitEvidence(
                input_version_id,
                None,
                None,
                None,
                None,
                (),
                (),
                False,
                False,
                False,
            ),
        )

    def _unit(self):
        raw = self.raw
        return P0UnitEvidence(
            1,
            raw.batch_identity.source_resource_id,
            raw.source_alias,
            raw.batch_identity.institution_id,
            "AUB",
            raw.batch_identity.business_date,
            "complete" if self.attached else "halted",
            True,
            1,
            1,
            1,
            raw.run_id,
            raw.cli_row_count,
            raw.cli_total_rows,
            raw.parsed_row_count,
            raw.manifest_raw_row_count,
            self.attached,
            P0EvidenceState.INPUT_COMMITTED if self.attached else P0EvidenceState.RAW_COMPLETE,
        )

    def attach_input_evidence(self, campaign_id, ordinal, input_version_id):
        if self.attachment_failure == "before":
            raise RuntimeError("sensitive-driver-detail")
        if self.attached is not None and self.attached != input_version_id:
            raise P0CampaignConflictError("immutable input")
        self.attached = input_version_id
        if self.attachment_failure == "after":
            raise RuntimeError("sensitive-driver-detail")
        return self._unit()

    def inspect_input_attachment(self, campaign_id, ordinal, input_version_id):
        self.inspected_tuples.append((campaign_id, ordinal, input_version_id))
        if self.attached and self.attached != input_version_id:
            raise P0CampaignConflictError("immutable input")
        return self._unit() if self.attached else None


def _service(root, boundary):
    commits = InputCommitService(
        connection_factory=lambda: boundary,
        repository_factory=lambda _connection: boundary,
        max_attempts=2,
        retry_backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )
    return P0IngestionService(
        manifest=MANIFEST,
        repository=boundary,
        input_commit_service=commits,
        raw_root=root,
        max_data_bytes=1_000_000,
    )


def test_identical_raw_replay_adopts_input_without_extra_commit(tmp_path):
    raw = _raw(tmp_path, [_row(), _row(), _row(系统流水号="trace-2", 交易状态="失败")])
    boundary = _MemoryBoundary(raw)
    before = {p.name: p.read_bytes() for p in (tmp_path / raw.relative_identity).iterdir()}
    first = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    boundary.raw = replace(raw, input_version_id=first.input_version_id)
    replay = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert first.status is P0InputStatus.COMMITTED
    assert replay.status is P0InputStatus.ALREADY_COMMITTED
    assert replay.input_version_id == first.input_version_id
    assert (first.result.accepted_count, first.result.duplicate_count) == (2, 1)
    assert len(boundary.commands) == 1
    assert boundary.commands[0].accepted_versions[0].transaction_time_utc == datetime(
        2026,
        7,
        31,
        16,
        1,
        tzinfo=UTC,
    )
    assert before == {p.name: p.read_bytes() for p in (tmp_path / raw.relative_identity).iterdir()}


@pytest.mark.parametrize(
    "updates",
    [
        {"系统流水号": ""},
        {"交易金额": "10.001"},
        {"交易金额": "10.0"},
        {"3DS费用": "0.001"},
        {"交易状态": "处理中"},
    ],
)
def test_invalid_row_records_quarantine_and_halts(tmp_path, updates):
    boundary = _MemoryBoundary(_raw(tmp_path, [_row(**updates)]))
    outcome = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert outcome.status is P0InputStatus.REJECTED
    assert outcome.result.quarantined_count == 1
    assert boundary.commands[0].findings[0].issue_code is not None
    assert boundary.attached is None


def test_same_key_different_content_records_conflicts_without_input(tmp_path):
    boundary = _MemoryBoundary(_raw(tmp_path, [_row(), _row(交易金额="11.00")]))
    outcome = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert outcome.status is P0InputStatus.REJECTED
    assert outcome.result.conflict_count == 2
    assert len(boundary.commands[0].conflict_versions) == 2
    assert boundary.attached is None


@pytest.mark.parametrize(
    ("updates", "code"),
    [
        ({"机构编号": "different-institution"}, "INSTITUTION_MISMATCH"),
        ({"交易时间": "2026/8/2 0:01"}, "BUSINESS_DATE_MISMATCH"),
        ({"卡号": "411111" + "1111111111"}, "PROHIBITED_CARD_DATA"),
        ({"卡号": "411111" + "1111111112"}, "PROHIBITED_CARD_DATA"),
    ],
)
def test_hard_rejection_records_safe_findings_preserving_raw(tmp_path, updates, code):
    raw = _raw(tmp_path, [_row(**updates)])
    boundary = _MemoryBoundary(raw)
    data = tmp_path / raw.relative_identity / "data.csv"
    before = data.read_bytes()
    outcome = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert outcome.status is P0InputStatus.REJECTED
    assert outcome.safe_error_code == code
    assert boundary.commands[0].findings[0].issue_code == code
    assert data.read_bytes() == before
    assert boundary.attached is None


def test_exact_controls_reject_truncation(tmp_path):
    boundary = _MemoryBoundary(_raw(tmp_path, [_row()], total=2))
    outcome = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert outcome.status is P0InputStatus.REJECTED
    assert outcome.safe_error_code == "TRUNCATED_BATCH"
    assert boundary.attached is None


@pytest.mark.parametrize("columns", [CARD_ORDER2_COLUMNS[:-1], (*CARD_ORDER2_COLUMNS, "extra")])
def test_schema_is_exactly_29_columns(tmp_path, columns):
    boundary = _MemoryBoundary(_raw(tmp_path, [_row()], columns=columns))
    outcome = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert outcome.status is P0InputStatus.REJECTED
    assert outcome.safe_error_code == "SCHEMA_DRIFT"


def test_zero_rows_commits_a_real_empty_input(tmp_path):
    boundary = _MemoryBoundary(_raw(tmp_path, []))
    outcome = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert outcome.status is P0InputStatus.COMMITTED
    assert outcome.result.accepted_count == outcome.result.raw_count == 0
    assert outcome.input_version_id is not None


@pytest.mark.parametrize("damage", ["incomplete", "hash", "durable_hash", "counts", "path"])
def test_untrusted_package_never_commits_or_attaches(tmp_path, damage):
    raw = _raw(tmp_path, [_row()])
    directory = tmp_path / raw.relative_identity
    if damage == "incomplete":
        (directory / "COMPLETE").unlink()
    elif damage == "hash":
        (directory / "data.csv").write_bytes(b"modified")
    elif damage == "durable_hash":
        raw = replace(raw, raw_sha256="b" * 64)
    elif damage == "counts":
        raw = replace(raw, cli_total_rows=2)
    else:
        raw = replace(raw, relative_identity="../escape")
    boundary = _MemoryBoundary(raw)
    with pytest.raises(P0InputIntegrityError) as caught:
        _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert str(tmp_path) not in str(caught.value)
    assert boundary.commands == []
    assert boundary.attached is None


@pytest.mark.parametrize("failure", ["before", "after"])
def test_attachment_unknown_outcome_inspects_exact_tuple(tmp_path, failure):
    boundary = _MemoryBoundary(_raw(tmp_path, [_row()]))
    boundary.attachment_failure = failure
    outcome = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert boundary.inspected_tuples == [(MANIFEST.campaign_id, 1, outcome.input_version_id)]
    assert outcome.status is (
        P0InputStatus.INPUT_COMMITTED if failure == "before" else P0InputStatus.COMMITTED
    )
    boundary.attachment_failure = None
    replay = _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert replay.status is P0InputStatus.ALREADY_COMMITTED
    assert len(boundary.commands) == 1


def test_partial_commit_evidence_halts_before_attachment(tmp_path):
    boundary = _MemoryBoundary(_raw(tmp_path, [_row()]))
    original = boundary.inspect_input_commit

    def partial(input_id):
        evidence = original(input_id)
        return replace(evidence, checkpoint_is_consistent=False) if evidence.result else evidence

    boundary.inspect_input_commit = partial
    with pytest.raises(P0InputIntegrityError):
        _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert boundary.attached is None


def test_contradictory_attachment_fails_closed(tmp_path):
    boundary = _MemoryBoundary(_raw(tmp_path, [_row()]))
    boundary.attached = "b" * 64
    with pytest.raises(P0InputIntegrityError):
        _service(tmp_path, boundary).commit_unit(MANIFEST.campaign_id, 1)
    assert boundary.attached == "b" * 64


_IMPORT_GUARD = """
import importlib.abc
import sys
sys.path.insert(0, sys.argv[1])
forbidden = ('cardbi.connector.smartbi.runner', 'cardbi.connector.smartbi.service')
class NoExecutionImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == name or fullname.startswith(name + '.') for name in forbidden):
            raise AssertionError('RAW path tried to load an executable boundary')
sys.meta_path.insert(0, NoExecutionImports())
"""


def _isolated_import_script(script, *arguments):
    # A fresh interpreter is necessary: other suites may already have loaded the
    # runner. This helper is only executed during the deferred final test phase.
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            script,
            str(Path(__file__).resolve().parents[3] / "src"),
            *map(str, arguments),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_ingestion_and_envelope_imports_do_not_load_runner():
    _isolated_import_script(
        _IMPORT_GUARD
        + """
from datetime import date
from cardbi.p0.ingestion import P0IngestionService
from cardbi.contracts import BatchIdentity
from cardbi.connector.smartbi.result import validate_result_envelope, SmartBiCliResult
batch = BatchIdentity('synthetic-resource', 'synthetic-institution', date(2026, 8, 1))
envelope = {
    'schemaVersion': 'cardbi.smartbi-cli-result.v1', 'status': 'success',
    'batch': {'sourceResourceId': 'synthetic-resource',
              'institutionId': 'synthetic-institution', 'businessDate': '2026-08-01'},
    'rows': {'rowCount': 0, 'totalRows': 0},
    'tool': {'name': 'smartbiaic', 'version': '1.0.0', 'expiresAt': '2026-09-01T00:00:00Z'},
    'credential': {'expiresAt': '2026-09-01T00:00:00Z'},
}
assert isinstance(validate_result_envelope(envelope, batch), SmartBiCliResult)
assert validate_result_envelope({}, batch).code == 'SMARTBI_SCHEMA_ERROR'
assert not any(name in sys.modules for name in forbidden)
"""
    )


def test_managed_raw_verification_and_candidate_do_not_load_runner(tmp_path):
    raw = _raw(tmp_path, [_row()])
    directory = tmp_path / raw.relative_identity
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    manifest.update(extractor_type="managed-smartbi-cli", source_tool_version="1.0.0")
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    original = (directory / "data.csv").read_text(encoding="utf-8").encode("gb18030")
    source_digest = hashlib.sha256(original).hexdigest()
    (directory / "source-export.csv").write_bytes(original)
    (directory / "source-export.csv.sha256").write_bytes(
        f"{source_digest}  source-export.csv\n".encode("ascii")
    )
    (directory / "source-evidence.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "file": "source-export.csv",
                "digest_file": "source-export.csv.sha256",
                "file_size": len(original),
                "sha256": source_digest,
                "retention": "raw-package",
                "encoding": "gb18030",
            }
        ),
        encoding="utf-8",
    )
    expiry = "2026-09-01T00:00:00Z"
    result = {
        "schemaVersion": "cardbi.smartbi-cli-result.v1",
        "status": "success",
        "batch": {
            "sourceResourceId": raw.batch_identity.source_resource_id,
            "institutionId": raw.batch_identity.institution_id,
            "businessDate": "2026-08-01",
        },
        "rows": {"rowCount": 1, "totalRows": 1},
        "tool": {"name": "smartbiaic", "version": "1.0.0", "expiresAt": expiry},
        "credential": {"expiresAt": expiry},
    }
    (directory / "cli-result.json").write_text(json.dumps(result), encoding="utf-8")
    producer = {
        "schemaVersion": "cardbi.smartbi-producer-result.v1",
        "query": {
            "sourceAlias": "card_order2.v1",
            "sourceResourceId": raw.batch_identity.source_resource_id,
            "institutionId": raw.batch_identity.institution_id,
            "businessDate": "2026-08-01",
            "startDate": "2026-08-01",
            "endDate": "2026-08-01",
            "toolVersion": "1.0.0",
            "toolExpiresAt": expiry,
            "credentialExpiresAt": expiry,
        },
        "result": result,
        "actualSourceAttemptCount": 1,
    }
    content = json.dumps(producer).encode()
    (directory / "producer-result.json").write_bytes(content)
    (directory / "producer-result.json.sha256").write_text(
        f"{hashlib.sha256(content).hexdigest()}  producer-result.json\n",
        encoding="ascii",
    )
    _isolated_import_script(
        _IMPORT_GUARD
        + """
from pathlib import Path
from cardbi.ingestion.raw_verifier import verify_raw_package
from cardbi.ingestion.card_order2.pipeline import ingest_verified_card_order2
package = verify_raw_package(Path(sys.argv[2]), 1, 1000000)
parsed = ingest_verified_card_order2(package)
assert parsed.candidate is not None and parsed.classification.accepted_count == 1
assert not any(name in sys.modules for name in forbidden)
""",
        directory,
    )


def test_package_executable_exports_remain_compatible_and_lazy():
    _isolated_import_script("""
import sys
sys.path.insert(0, sys.argv[1])
import cardbi.connector.smartbi as package
assert 'cardbi.connector.smartbi.service' not in sys.modules
assert 'cardbi.connector.smartbi.runner' not in sys.modules
assert package.SmartBiSettings is not None
try:
    package.SmartBiSecret
except AttributeError:
    pass
else:
    raise AssertionError('legacy secret must not be a runtime package export')
try:
    package.unsupported_export
except AttributeError:
    pass
else:
    raise AssertionError('unknown package attribute must fail')
assert 'cardbi.connector.smartbi.service' not in sys.modules
for name in ('BoundedRetryPolicy', 'RetryPolicy', 'SmartBiCliExtractor'):
    value = getattr(package, name)
    from cardbi.connector.smartbi import service
    assert value is getattr(service, name)
    assert getattr(package, name) is value
assert set(package.__all__) == {
    'BoundedRetryPolicy', 'RetryPolicy', 'SmartBiCliExtractor', 'SmartBiSettings',
    'SmartBiArtifactEvidence', 'SmartBiArtifactInspector', 'ExistingCliProfileBinding'
}
""")
