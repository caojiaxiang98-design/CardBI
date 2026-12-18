"""Concrete recorded-provider bridge; synthetic seams, real CSV conversion."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import importlib
import importlib.util
import os
from pathlib import Path
from typing import Any

import pytest

from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.ingestion import LocalValidationError
from tests.unit.local_validation.test_ingestion import _wrapper_case
from tests.unit.local_validation.test_ingestion import csv_bytes, row
from tests.unit.local_validation.test_storage import synthetic_settings, safe_facts, abundant_space


def api():
    assert importlib.util.find_spec("cardbi.local_validation.source_authority") is not None, (
        "concrete recorded source authority bridge missing"
    )
    return importlib.import_module("cardbi.local_validation.source_authority")


class _RecordedStore:
    """Only the public tuple API; no private record paths or candidate echo."""

    def __init__(self, reader):
        self.reader = reader
        self.settings = synthetic_settings(reader.root)

    @contextmanager
    def hold_recorded(self, attempt):
        with self.reader.hold(attempt, self.reader.evidence) as held:
            yield self.reader.evidence, held


def bridge(tmp_path, reader):
    return api().RecordedLocalInputSourceAuthority(
        artifact_store=_RecordedStore(reader), acl_reader=safe_facts, free_bytes=abundant_space
    )


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gb18030"])
@pytest.mark.parametrize("empty", [False, True])
def test_recorded_bridge_keeps_borrowed_and_canonical_authority_through_consumer(
    tmp_path, monkeypatch, encoding, empty
):
    attempt, evidence, reader = _wrapper_case(
        tmp_path, encoding=encoding, **({"rows": []} if empty else {})
    )
    module = api()
    original = module.validate_held_local_source
    held_canonical = []

    def validate(evidence, canonical, *, private_work_root, before_write=None):
        assert reader.active
        held_canonical.append(canonical)
        return original(
            evidence, canonical, private_work_root=private_work_root, before_write=before_write
        )

    monkeypatch.setattr(module, "validate_held_local_source", validate)
    with bridge(tmp_path, reader).hold(attempt) as candidate:
        assert reader.active and not reader.exited
        assert candidate.evidence == evidence
        assert candidate.raw_count == candidate.accepted_count == (0 if empty else 1)
        assert candidate.source_encoding == encoding
        assert not hasattr(candidate, "committed_at_utc")
        assert held_canonical[0].canonical_file_size > 0
        held_canonical[0].copy_canonical_to(tmp_path / "consumer-held-copy.csv")
    assert reader.exited and not reader.active and reader.borrowed_alive_after_consumer
    with pytest.raises(Exception):
        held_canonical[0].copy_canonical_to(tmp_path / "after-exit-copy.csv")


@pytest.mark.parametrize("stage", ["before", "after-validation", "consumer", "exit"])
def test_recorded_bridge_rejects_identity_loss_at_every_hold_boundary(tmp_path, monkeypatch, stage):
    attempt, _, reader = _wrapper_case(tmp_path)
    if stage == "before":
        reader.revoked = True
    elif stage == "exit":
        reader.reject_on_exit = True
    elif stage == "after-validation":
        module = api()
        original = module.validate_held_local_source

        def validate(*args, **kwargs):
            candidate = original(*args, **kwargs)
            reader.revoked = True
            return candidate

        monkeypatch.setattr(module, "validate_held_local_source", validate)
    with pytest.raises(LocalValidationError) as error:
        with bridge(tmp_path, reader).hold(attempt):
            if stage == "consumer":
                reader.revoked = True
    assert error.value.code is LocalErrorCode.SOURCE_INCOMPLETE
    assert not reader.active
    assert "private-artifact" not in str(error.value)


def test_recorded_bridge_does_not_reopen_borrowed_original(tmp_path, monkeypatch):
    from cardbi.connector.smartbi import encoding

    attempt, _, reader = _wrapper_case(tmp_path)
    original = encoding._open_guarded_source

    def open_only_private_copies(path):
        assert path != tmp_path / "synthetic-held.csv"
        return original(path)

    monkeypatch.setattr(encoding, "_open_guarded_source", open_only_private_copies)
    with bridge(tmp_path, reader).hold(attempt) as candidate:
        assert candidate.accepted_count == 1


@pytest.mark.parametrize("field", ["attempt_id", "reuse_key", "response_sha256", "cleanup"])
def test_recorded_bridge_rejects_mismatched_provider_evidence(tmp_path, field):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    changed = {
        "attempt_id": "other-attempt",
        "reuse_key": replace(evidence.reuse_key, binding_generation="other-binding"),
        "response_sha256": "f" * 64,
        "cleanup": replace(evidence.cleanup, active_process_count=None),
    }
    reader.evidence = replace(evidence, **{field: changed[field]})
    with pytest.raises(LocalValidationError):
        with bridge(tmp_path, reader).hold(attempt):
            pytest.fail("invalid recorded evidence reached consumer")
    assert not reader.active


def test_recorded_bridge_preserves_exact_consumer_error_and_releases_holds(tmp_path):
    attempt, _, reader = _wrapper_case(tmp_path)
    failure = RuntimeError("consumer-only-marker")
    with pytest.raises(RuntimeError) as error:
        with bridge(tmp_path, reader).hold(attempt):
            raise failure
    assert error.value is failure
    assert reader.exited and not reader.active


def test_recorded_bridge_does_not_create_unprovisioned_work_root(tmp_path):
    attempt, _, reader = _wrapper_case(tmp_path)
    authority = bridge(tmp_path, reader)
    work = authority._store.settings.temp_root
    work.rmdir()
    with pytest.raises(LocalValidationError):
        with authority.hold(attempt):
            pytest.fail("unprovisioned work root accepted")
    assert not work.exists()


@pytest.mark.parametrize("code", [LocalErrorCode.PLAN_STALE, LocalErrorCode.CLEANUP_UNKNOWN])
def test_recorded_bridge_preserves_closed_provider_denial(tmp_path, code):
    attempt, _, reader = _wrapper_case(tmp_path)
    reader.reject = code
    with pytest.raises(LocalValidationError) as error:
        with bridge(tmp_path, reader).hold(attempt):
            pytest.fail("denied provider reached consumer")
    assert error.value.code is code


def test_recorded_bridge_requires_canonical_authority_until_exit(tmp_path, monkeypatch):
    attempt, _, reader = _wrapper_case(tmp_path)
    module = api()
    original = module.validate_held_local_source
    canonical_objects = []

    def validate(evidence, canonical, *, private_work_root, before_write=None):
        result = original(
            evidence, canonical, private_work_root=private_work_root, before_write=before_write
        )
        canonical_objects.append(canonical)
        return result

    monkeypatch.setattr(module, "validate_held_local_source", validate)
    with pytest.raises(LocalValidationError):
        with bridge(tmp_path, reader).hold(attempt):
            canonical_objects[0].close()
    assert not reader.active


@pytest.mark.parametrize(
    "phase",
    ["none", "source", "outer", "original-copy", "copies", "verification-source", "complete"],
)
def test_recorded_bridge_admits_each_scratch_phase_and_needs_no_exit_copy(
    tmp_path, monkeypatch, phase
):
    from cardbi.local_validation import storage

    attempt, _, reader = _wrapper_case(tmp_path)
    authority = bridge(tmp_path, reader)
    settings = authority._store.settings
    raw = len(reader.payload)
    canonical = len(reader.payload.replace(b"\r\n", b"\n"))
    budget = {
        "none": 0,
        "source": raw,
        "outer": raw + canonical,
        "original-copy": 2 * raw + canonical,
        "copies": 2 * (raw + canonical),
        "verification-source": 3 * raw + 2 * canonical,
        "complete": 3 * (raw + canonical),
    }[phase]
    outside = settings.policy.max_storage_bytes - budget
    monkeypatch.setattr(
        storage,
        "_scratch_external_usage",
        lambda s, r, excluded: outside,
    )
    if phase == "complete":
        with authority.hold(attempt) as candidate:
            assert candidate.accepted_count == 1
    else:
        with pytest.raises(LocalValidationError) as error:
            with authority.hold(attempt):
                pytest.fail("unadmitted scratch reached commit consumer")
        assert error.value.code is LocalErrorCode.LIMIT_EXCEEDED
        assert str(tmp_path) not in str(error.value)
    assert not reader.active
    assert list(settings.temp_root.iterdir()) == []


def native_source_case(root: Path, *, empty: bool = False) -> tuple[Any, ...]:
    """Accepted source harness, own valid analytical CSV; no real CLI/profile data."""
    from cardbi.ingestion.card_order2.schema import (
        CARD_ORDER2_DEDUP_VERSION,
        CARD_ORDER2_PARSER_VERSION,
    )
    from tests.unit.local_validation.test_source import setup

    runner, attempt, context, ledger, child, store, settings = setup(root)
    attempt = replace(
        attempt,
        reuse_key=replace(
            attempt.reuse_key,
            parser_version=CARD_ORDER2_PARSER_VERSION,
            dedup_version=CARD_ORDER2_DEDUP_VERSION,
        ),
    )
    ledger.attempt = attempt
    context = replace(context, deadline_utc=datetime.now(UTC) + timedelta(seconds=60))
    payload = csv_bytes([] if empty else [row(**{"交易时间": "2026/9/1 0:30"})])
    child.script.write_text(
        "import json, pathlib, sys\n"
        "scenario, counter, ready, release = sys.argv[1:5]\n"
        "args = sys.argv[5:]\n"
        "counter = pathlib.Path(counter)\n"
        "counter.write_text(str(int(counter.read_text()) + 1) if counter.exists() else '1')\n"
        "output = pathlib.Path(args[args.index('--output') + 1])\n"
        f"output.write_bytes({payload!r})\n"
        f"count = {0 if empty else 1}\n"
        "print(json.dumps({'ok':True, 'data':{'outputPath':str(output), 'rowCount':count}, "
        "'meta':{'totalRows':count}, 'tool':{'version':'opaque-synthetic-native'}}))\n",
        encoding="utf-8",
    )
    return runner, attempt, context, ledger, child, store, settings


@pytest.mark.skipif(os.name != "nt", reason="actual Windows synthetic source child")
@pytest.mark.parametrize("empty", [False, True])
def test_actual_native_source_recorded_provider_and_concrete_bridge(tmp_path, monkeypatch, empty):
    from cardbi.local_validation.local_source_artifacts import LocalSourceArtifactStore
    from tests.unit.local_validation.test_source import protected_facts

    runner, attempt, context, ledger, child, _, settings = native_source_case(tmp_path, empty=empty)
    evidence = runner.run(attempt, context)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("offline source replay"))
    # Fresh store proves this is persisted evidence, not an in-memory registry.
    store = LocalSourceArtifactStore(settings, acl_reader=protected_facts)
    authority = api().RecordedLocalInputSourceAuthority(
        artifact_store=store,
        acl_reader=protected_facts,
        free_bytes=abundant_space,
    )
    with authority.hold(ledger.attempt) as candidate:
        assert candidate.evidence == evidence
        assert candidate.raw_count == candidate.accepted_count == (0 if empty else 1)
    with authority.hold(ledger.attempt) as replay:
        assert replay == candidate
    changed = replace(attempt, reuse_key=replace(attempt.reuse_key, binding_generation="changed"))
    with pytest.raises(LocalValidationError):
        with authority.hold(changed):
            pytest.fail("changed recorded attempt accepted")
    with store.hold_recorded(ledger.attempt) as (_, held):
        original_path = held.reserved_output.path
    original_path.write_bytes(b"synthetic-corrupted-held-original")
    with pytest.raises(LocalValidationError):
        with authority.hold(ledger.attempt):
            pytest.fail("corrupt recorded original accepted")
    assert child.counter.read_text() == "1" and ledger.reservations == 1
