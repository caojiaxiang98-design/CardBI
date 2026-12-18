"""Recorded-source authority: one native synthetic launch, then offline held reads."""

from dataclasses import replace
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from cardbi.contracts.report_input import _canonical, _wire
from cardbi.local_validation.contracts import LocalAttemptState, LocalSourceEvidence
from cardbi.local_validation.local_source_artifacts import (
    LocalSourceArtifactStore,
    LocalSourceError,
)
from tests.unit.local_validation.test_source import protected_facts, setup

pytestmark = pytest.mark.skipif(os.name != "nt", reason="actual Windows synthetic source child")


@pytest.fixture
def recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ...]:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    evidence = runner.run(attempt, context)
    assert evidence.state is LocalAttemptState.EXTRACTED
    monkeypatch.setattr(
        "subprocess.Popen", lambda *a, **k: pytest.fail("offline reader launched source")
    )
    yield attempt, evidence, child, settings, ledger
    assert child.counter.read_text() == "1" and ledger.reservations == 1


def _open(store: LocalSourceArtifactStore, attempt: Any) -> Any:
    assert callable(getattr(store, "hold_recorded", None)), "recorded held authority API missing"
    return store.hold_recorded(attempt)


def _seal(path: Path, record: dict[str, Any], receipt: dict[str, Any]) -> None:
    """Trusted synthetic corruption seam: reseal to test more than a stale checksum."""
    data = _canonical(record)
    (path / "record.json").write_bytes(data)
    receipt["record_sha256"] = hashlib.sha256(data).hexdigest()
    receipt["evidence_sha256"] = hashlib.sha256(_canonical(record["evidence"])).hexdigest()
    (path / "receipt.json").write_bytes(_canonical(receipt))


def test_hold_recorded_decodes_exact_evidence_and_borrows_original_without_query(
    recorded: tuple[Any, ...],
) -> None:
    attempt, expected, child, settings, ledger = recorded
    store = LocalSourceArtifactStore(settings, acl_reader=protected_facts)
    with _open(store, attempt) as pair:
        assert type(pair) is tuple and len(pair) == 2
        evidence, held = pair
        assert type(evidence) is LocalSourceEvidence and evidence == expected
        assert held.original.read() == b"synthetic,original\n"
        assert hashlib.sha256(held.response_bytes).hexdigest() == expected.response_sha256
        assert held.observed_version == "arbitrary future 9999.0-preview"
        held.reserved_output.assert_identity()
        held.assert_identity()
    assert held.original.closed
    with pytest.raises(LocalSourceError):
        held.assert_identity()
    # Existing consumer API must still authenticate the same producer result.
    with store.hold(attempt, expected) as old:
        assert old.original.read() == b"synthetic,original\n"


@pytest.mark.parametrize(
    "case",
    [
        "extra-record",
        "extra-evidence",
        "extra-reuse",
        "extra-cleanup",
        "extra-receipt",
        "bool-count",
        "null-count",
        "bool-raw-size",
        "bool-exit",
        "int-timeout",
        "naive-time",
        "offset-time",
        "noncanonical-time",
        "reverse-time",
        "cleanup-time",
        "cleanup-none",
        "cleanup-false",
        "cleanup-attempt",
        "cleanup-digest",
        "record-cleanup",
        "reuse",
        "state",
        "version",
        "outcome-status",
        "outcome-count",
        "outcome-exit",
        "request-limit",
        "response-count",
        "receipt-cleanup-digest",
    ],
)
def test_recorded_authority_rejects_resealed_structural_or_semantic_mismatch(
    recorded: tuple[Any, ...],
    case: str,
) -> None:
    attempt, evidence, child, settings, ledger = recorded
    path = settings.evidence_root / attempt.attempt_id
    record = json.loads((path / "record.json").read_bytes())
    receipt = json.loads((path / "receipt.json").read_bytes())
    value = record["evidence"]
    if case.startswith("extra-"):
        target = {
            "extra-record": record,
            "extra-evidence": value,
            "extra-reuse": value["reuse_key"],
            "extra-cleanup": value["cleanup"],
            "extra-receipt": receipt,
        }[case]
        target["unrecognized"] = "synthetic"
    elif case == "bool-count":
        value["authoritative_count"] = True
    elif case == "null-count":
        value["authoritative_count"] = None
    elif case == "bool-raw-size":
        value["raw_size_bytes"] = True
    elif case == "bool-exit":
        value["exit_code"] = False
    elif case == "int-timeout":
        value["timed_out"] = 0
    elif case == "naive-time":
        value["started_at_utc"] = "2026-09-01T00:00:00.000000"
    elif case == "offset-time":
        value["started_at_utc"] = "2026-09-01T08:00:00.000000+08:00"
    elif case == "noncanonical-time":
        value["started_at_utc"] = "2026-09-01T00:00:00Z"
    elif case == "reverse-time":
        value["finished_at_utc"] = _wire(evidence.started_at_utc - timedelta(seconds=1))
    elif case == "cleanup-time":
        value["cleanup"]["checked_at_utc"] = _wire(evidence.started_at_utc - timedelta(seconds=1))
    elif case == "cleanup-none":
        value["cleanup"]["active_process_count"] = None
    elif case == "cleanup-false":
        value["cleanup"]["containment_verified"] = False
    elif case == "cleanup-attempt":
        value["cleanup"]["attempt_id"] = "other-attempt"
    elif case == "cleanup-digest":
        value["cleanup"]["evidence_sha256"] = "a" * 64
    elif case == "record-cleanup":
        record["cleanup"]["remote_effect_unknown"] = False
    elif case == "reuse":
        value["reuse_key"]["parser_version"] = "other-parser"
    elif case == "state":
        value["state"] = "unknown"
    elif case == "version":
        value["contract_version"] = "cardbi.local-source.v999"
    elif case == "outcome-status":
        record["outcome"]["status"] = "timed_out"
    elif case == "outcome-count":
        record["outcome"]["active_process_count"] = False
    elif case == "outcome-exit":
        record["outcome"]["exit_code"] = False
    elif case == "request-limit":
        record["request"]["limit"] = False
    elif case == "receipt-cleanup-digest":
        receipt["cleanup_event_sha256"] = "not-a-digest"
    elif case == "response-count":
        response_path = path / "response.bin"
        response = json.loads(response_path.read_bytes())
        response["data"]["rowCount"] = response["meta"]["totalRows"] = 2
        response_path.write_bytes(_canonical(response))
        details = response_path.stat()
        record["files"]["response.bin"].update(
            size=details.st_size,
            mtime_ns=details.st_mtime_ns,
            sha256=hashlib.sha256(response_path.read_bytes()).hexdigest(),
        )
        value["response_sha256"] = record["files"]["response.bin"]["sha256"]
    if case.startswith("outcome-"):
        # Keep the cleanup digest coherent so outcome validation, not a stale
        # hash, has to reject the invalid success/zero primitive.
        outcome_sha = hashlib.sha256(_canonical(record["outcome"])).hexdigest()
        record["cleanup"]["evidence_sha256"] = outcome_sha
        value["cleanup"]["evidence_sha256"] = outcome_sha
    _seal(path, record, receipt)
    with pytest.raises(LocalSourceError) as failure:
        with _open(LocalSourceArtifactStore(settings, acl_reader=protected_facts), attempt):
            pytest.fail("untrusted recorded source admitted")
    assert str(settings.storage_root) not in str(failure.value)


@pytest.mark.parametrize(
    "case",
    [
        "missing-record",
        "missing-receipt",
        "bad-receipt-hash",
        "bad-raw",
        "nonfinite",
        "duplicate-key",
    ],
)
def test_recorded_authority_rejects_missing_or_tampered_protected_files(
    recorded: tuple[Any, ...],
    case: str,
) -> None:
    attempt, evidence, child, settings, ledger = recorded
    path = settings.evidence_root / attempt.attempt_id
    if case in ("missing-record", "missing-receipt"):
        name = "record.json" if case == "missing-record" else "receipt.json"
        (path / name).rename(path / (name + ".withheld"))
    elif case == "bad-receipt-hash":
        receipt = json.loads((path / "receipt.json").read_bytes())
        receipt["record_sha256"] = "f" * 64
        (path / "receipt.json").write_bytes(_canonical(receipt))
    elif case == "bad-raw":
        (path / "original.csv").write_bytes(b"changed synthetic original")
    elif case == "nonfinite":
        (path / "record.json").write_bytes(b'{"evidence":NaN}')
    else:
        (path / "record.json").write_bytes(b'{"evidence":null,"evidence":null}')
    with pytest.raises(LocalSourceError) as failure:
        with _open(LocalSourceArtifactStore(settings, acl_reader=protected_facts), attempt):
            pytest.fail("tampered protected source admitted")
    assert str(settings.storage_root) not in str(failure.value)


@pytest.mark.parametrize("explicit", [False, True])
def test_recorded_receipt_authority_remains_held_through_consumer_exit(
    recorded: tuple[Any, ...],
    explicit: bool,
) -> None:
    attempt, evidence, child, settings, ledger = recorded
    changed = False

    def reader(path: Path) -> Any:
        facts = protected_facts(path)
        return (
            replace(facts, untrusted_writers=True)
            if changed and path.name == "receipt.json"
            else facts
        )

    with pytest.raises(LocalSourceError):
        with _open(LocalSourceArtifactStore(settings, acl_reader=reader), attempt) as (_, held):
            changed = True
            if explicit:
                held.assert_identity()
    assert held.original.closed


def test_recorded_hold_preserves_consumer_failure(recorded: tuple[Any, ...]) -> None:
    attempt, evidence, child, settings, ledger = recorded
    sentinel = ValueError("synthetic validator refusal")
    with pytest.raises(ValueError) as failure:
        with _open(LocalSourceArtifactStore(settings, acl_reader=protected_facts), attempt):
            raise sentinel
    assert failure.value is sentinel


def test_recorded_receipt_replacement_is_prevented_or_detected_while_held(
    recorded: tuple[Any, ...],
) -> None:
    attempt, evidence, child, settings, ledger = recorded
    receipt = settings.evidence_root / attempt.attempt_id / "receipt.json"
    store = LocalSourceArtifactStore(settings, acl_reader=protected_facts)
    replaced = False
    try:
        with _open(store, attempt) as (_, held):
            try:
                receipt.rename(receipt.with_suffix(".replaced"))
            except PermissionError:
                # Real Windows held no-delete lease rejects the replacement.
                held.assert_identity()
                return
            replaced = True
            receipt.write_bytes(b"{}")
            held.assert_identity()
    except LocalSourceError:
        assert replaced
    else:
        pytest.fail("receipt replacement was neither prevented nor detected")


def test_incomplete_native_source_with_no_receipt_cannot_be_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path, "missing-response")
    evidence = runner.run(attempt, context)
    assert evidence.state is not LocalAttemptState.EXTRACTED
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("reader retried source"))
    with pytest.raises(LocalSourceError):
        with _open(store, attempt):
            pytest.fail("incomplete source promoted")
    assert child.counter.read_text() == "1" and ledger.reservations == 1


def test_recorded_complete_native_zero_is_not_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, attempt, context, ledger, child, store, settings = setup(tmp_path)
    child.script.write_text(
        "import json,sys;from pathlib import Path;"
        "counter=Path(sys.argv[2]);counter.write_text('1');"
        "output=Path(sys.argv[sys.argv.index('--output')+1]);"
        "output.write_bytes(b'synthetic,original\\n');"
        "print(json.dumps({'ok':True,'data':{'outputPath':str(output),'rowCount':0},'meta':{'totalRows':0}}))",
        encoding="utf-8",
    )
    expected = runner.run(attempt, context)
    assert expected.state is LocalAttemptState.EXTRACTED and expected.authoritative_count == 0
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("reader retried source"))
    with _open(store, attempt) as (evidence, held):
        assert evidence == expected and evidence.authoritative_count == 0
        assert held.original.read() == b"synthetic,original\n"
    assert child.counter.read_text() == "1" and ledger.reservations == 1
