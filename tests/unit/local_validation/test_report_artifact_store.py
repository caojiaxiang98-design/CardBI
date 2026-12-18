"""Actual synthetic file holds; no source/SQL/profile reads or ACL provisioning."""

from dataclasses import replace
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import threading
from typing import Any

import pytest

from cardbi.contracts.report_input import SafeCode, SnapshotContractError, _canonical
from cardbi.local_validation.report_artifacts import (
    HTML_KIND,
    RECEIPT_KIND,
    LocalReportArtifactStore,
    read_held_report_artifact,
)
from tests.unit.local_validation.test_storage import abundant_space, safe_facts, synthetic_settings

NOW = datetime(2026, 10, 20, 0, 0, tzinfo=UTC)
CONTENT = b"<html>synthetic local report</html>"


def api() -> Any:
    assert importlib.util.find_spec("cardbi.local_validation.report_artifact_store") is not None, (
        "protected report artifact provider missing"
    )
    return importlib.import_module("cardbi.local_validation.report_artifact_store")


def facts(path: Path) -> Any:
    return replace(safe_facts(path), protected=True)


def setup(root: Path, **kwargs: Any) -> tuple[Any, Any, list[datetime]]:
    root.mkdir(parents=True, exist_ok=True)
    settings = synthetic_settings(root)
    clock = [NOW]
    store = api().ProtectedLocalReportArtifactStore(
        settings,
        acl_reader=kwargs.pop("acl_reader", facts),
        free_bytes=kwargs.pop("free_bytes", abundant_space),
        clock=lambda: clock[0],
        **kwargs,
    )
    return store, settings, clock


def stage(store: LocalReportArtifactStore, **changes: Any) -> Any:
    arguments: dict[str, Any] = dict(
        artifact_id="a" * 64,
        kind=HTML_KIND,
        snapshot_id="b" * 64,
        owner_ref="synthetic-actor",
        content=CONTENT,
        created_at_utc=NOW,
    )
    arguments.update(changes)
    return store.stage(**arguments)


def stored_bytes(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("kind", [HTML_KIND, RECEIPT_KIND])
def test_real_stage_hold_exact_binding_and_context_lifetime(tmp_path: Path, kind: str) -> None:
    store, settings, clock = setup(tmp_path)
    provider: LocalReportArtifactStore = store
    with stage(provider, kind=kind) as held:
        metadata = held.metadata
        assert metadata.artifact_id == "a" * 64 and metadata.kind == kind
        assert metadata.owner_ref == "synthetic-actor" and metadata.snapshot_id == "b" * 64
        assert metadata.content_sha256 == hashlib.sha256(CONTENT).hexdigest()
        assert metadata.size_bytes == len(CONTENT)
        assert metadata.created_at_utc == NOW and metadata.expires_at_utc == NOW + timedelta(
            days=30
        )
        assert "/" not in metadata.object_key and "\\" not in metadata.object_key
        assert read_held_report_artifact(held, metadata, NOW) == CONTENT
        held.assert_identity()
    with pytest.raises(SnapshotContractError):
        held.read_bytes(1000)
    with provider.hold(metadata) as reopened:
        assert reopened.metadata == metadata and reopened.read_bytes(len(CONTENT)) == CONTENT
        with pytest.raises(SnapshotContractError):
            reopened.read_bytes(len(CONTENT) - 1)
        with pytest.raises(SnapshotContractError):
            reopened.read_bytes(True)
    data = stored_bytes(settings.report_root)
    assert len(data) == 3
    assert all(str(settings.storage_root).encode() not in item for item in data.values())
    assert all(b"owner_token" not in item for item in data.values())


def test_idempotent_stage_keeps_original_expiry_and_nested_holds_do_not_deadlock(
    tmp_path: Path,
) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as first:
        original = first.metadata
        before = stored_bytes(settings.report_root)
        clock[0] += timedelta(days=1)
        with stage(store, created_at_utc=clock[0]) as repeated:
            assert repeated.metadata == original
            assert repeated.read_bytes(1000) == CONTENT
        # Task6 keeps HTML held while staging a separate publication receipt.
        with stage(
            store, artifact_id="c" * 64, kind=RECEIPT_KIND, created_at_utc=clock[0]
        ) as proof:
            assert proof.metadata.kind == RECEIPT_KIND
            first.assert_identity()
    original_directory = settings.report_root / original.object_key
    assert stored_bytes(original_directory) == {
        str(Path(name).relative_to(original.object_key)): value for name, value in before.items()
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"content": b"other synthetic bytes"},
        {"owner_ref": "other-actor"},
        {"snapshot_id": "c" * 64},
        {"kind": RECEIPT_KIND},
    ],
)
def test_same_identity_different_binding_never_overwrites(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    before = stored_bytes(settings.report_root)
    with pytest.raises(SnapshotContractError) as failure:
        with stage(store, **changes):
            pytest.fail("immutable binding overwritten")
    assert failure.value.code == SafeCode.CONFLICTING_VERSION
    assert stored_bytes(settings.report_root) == before
    with store.hold(metadata) as held:
        assert held.read_bytes(1000) == CONTENT


@pytest.mark.parametrize(
    "changes",
    [
        {"artifact_id": "../escape"},
        {"snapshot_id": "wrong"},
        {"kind": "external"},
        {"content": b""},
        {"content": bytearray(b"not immutable")},
        {"created_at_utc": NOW.replace(tzinfo=None)},
        {"created_at_utc": NOW + timedelta(seconds=1)},
        {"owner_ref": "D:/synthetic/private-path"},
    ],
)
def test_invalid_stage_arguments_fail_before_object_creation(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    store, settings, clock = setup(tmp_path)
    with pytest.raises(SnapshotContractError):
        with stage(store, **changes):
            pytest.fail("invalid stage admitted")
    assert list(settings.report_root.iterdir()) == []


def test_expiry_and_future_clock_checks_never_renew_retention(tmp_path: Path) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    before = stored_bytes(settings.report_root)
    clock[0] = NOW - timedelta(seconds=1)
    with pytest.raises(SnapshotContractError):
        with store.hold(metadata):
            pytest.fail("future stored artifact accepted")
    clock[0] = NOW + timedelta(days=30)
    with pytest.raises(SnapshotContractError):
        with store.hold(metadata):
            pytest.fail("expired artifact accepted")
    with pytest.raises(SnapshotContractError):
        with stage(store, created_at_utc=clock[0]):
            pytest.fail("stage renewed expired retention")
    assert stored_bytes(settings.report_root) == before


@pytest.mark.parametrize("filename", ["payload.bin", "metadata.json", "complete.json"])
def test_held_replacement_is_natively_prevented_or_identity_detected(
    tmp_path: Path, filename: str
) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    replaced = False
    try:
        with store.hold(metadata) as held:
            target = settings.report_root / metadata.object_key / filename
            try:
                target.rename(target.with_suffix(".replaced"))
            except PermissionError:
                held.assert_identity()
                return
            replaced = True
            target.write_bytes(b"replacement synthetic")
            held.assert_identity()
    except SnapshotContractError:
        assert replaced
    else:
        pytest.fail("replacement was neither prevented nor detected")


@pytest.mark.parametrize("target", ["root", "ancestor", "file"])
def test_changed_acl_authority_fails_on_consumer_exit(tmp_path: Path, target: str) -> None:
    changed = False

    def reader(path: Path) -> Any:
        observed = facts(path)
        deny = (
            (target == "root" and path.name == "reports")
            or (target == "ancestor" and path.name == "storage")
            or (target == "file" and path.name == "payload.bin")
        )
        return replace(observed, untrusted_writers=True) if changed and deny else observed

    store, settings, clock = setup(tmp_path, acl_reader=reader)
    with pytest.raises(SnapshotContractError):
        with stage(store) as held:
            changed = True
    with pytest.raises(SnapshotContractError):
        held.assert_identity()


def test_native_missing_acl_and_unprotected_root_fail_closed(tmp_path: Path) -> None:
    store, settings, clock = setup(tmp_path, acl_reader=lambda _: None)
    with pytest.raises(SnapshotContractError):
        with stage(store):
            pytest.fail("unknown ACL admitted")
    unsafe = api().ProtectedLocalReportArtifactStore(
        settings, acl_reader=safe_facts, free_bytes=abundant_space, clock=lambda: NOW
    )
    with pytest.raises(SnapshotContractError):
        with stage(unsafe):
            pytest.fail("unprotected report root admitted")
    assert list(settings.report_root.iterdir()) == []


def test_missing_root_is_not_provisioned(tmp_path: Path) -> None:
    store, settings, clock = setup(tmp_path)
    settings.report_root.rename(settings.storage_root / "reports.withheld")
    with pytest.raises(SnapshotContractError):
        with stage(store):
            pytest.fail("missing private root provisioned")
    assert not settings.report_root.exists()


@pytest.mark.parametrize(
    "case",
    [
        "unknown-key",
        "bool-size",
        "nonfinite",
        "duplicates",
        "wrong-version",
        "digest",
        "naive-time",
        "future-time",
        "extended-expiry",
    ],
)
def test_persisted_metadata_corruption_is_rejected(tmp_path: Path, case: str) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    path = settings.report_root / metadata.object_key
    raw = json.loads((path / "metadata.json").read_bytes())
    if case == "unknown-key":
        raw["unrecognized"] = True
    elif case == "bool-size":
        raw["metadata"]["size_bytes"] = True
    elif case == "wrong-version":
        raw["version"] = "unknown-artifact.v999"
    elif case == "digest":
        raw["metadata"]["content_sha256"] = "f" * 64
    elif case == "naive-time":
        raw["metadata"]["created_at_utc"] = "2026-10-20T00:00:00.000000"
    elif case == "future-time":
        raw["metadata"]["created_at_utc"] = "2026-10-21T00:00:00.000000Z"
        raw["metadata"]["expires_at_utc"] = "2026-11-20T00:00:00.000000Z"
    elif case == "extended-expiry":
        raw["metadata"]["expires_at_utc"] = "2026-11-20T00:00:00.000000Z"
    if case == "nonfinite":
        data = b'{"metadata":NaN}'
    elif case == "duplicates":
        data = b'{"metadata":null,"metadata":null}'
    else:
        data = _canonical(raw)
    (path / "metadata.json").write_bytes(data)
    # Keep completion's metadata checksum coherent: codec/metadata binding must
    # reject these mutations, not merely a stale checksum.
    marker = json.loads((path / "complete.json").read_bytes())
    marker["metadata_sha256"] = hashlib.sha256(data).hexdigest()
    (path / "complete.json").write_bytes(_canonical(marker))
    with pytest.raises(SnapshotContractError) as failure:
        with store.hold(metadata):
            pytest.fail("corrupt metadata admitted")
    assert str(settings.storage_root) not in str(failure.value)


def test_modified_payload_and_wrong_exact_metadata_are_not_held(tmp_path: Path) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    with pytest.raises(SnapshotContractError):
        with store.hold(replace(metadata, owner_ref="other-actor")):
            pytest.fail("metadata mismatch")
    (settings.report_root / metadata.object_key / "payload.bin").write_bytes(b"x" * len(CONTENT))
    with pytest.raises(SnapshotContractError):
        with store.hold(metadata):
            pytest.fail("payload digest mismatch admitted")


@pytest.mark.parametrize("failure_at", [1, 2, 3])
def test_fsync_failure_retains_partial_object_and_cannot_be_retried_as_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_at: int
) -> None:
    store, settings, clock = setup(tmp_path)
    real = os.fsync
    calls = 0

    def fail(descriptor: int) -> None:
        nonlocal calls
        calls += 1
        if calls == failure_at:
            raise OSError("synthetic private fsync failure")
        real(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(SnapshotContractError) as failure:
            with stage(store):
                pytest.fail("partial stage acknowledged")
        assert str(settings.storage_root) not in str(failure.value)
        assert "synthetic private" not in str(failure.value)
    before = stored_bytes(settings.report_root)
    assert before and not any(name.endswith("/complete.json") for name in before)
    with pytest.raises(SnapshotContractError):
        with stage(store):
            pytest.fail("partial failed object promoted or overwritten")
    assert stored_bytes(settings.report_root) == before


@pytest.mark.parametrize("reader", [False, True])
def test_consumer_exception_propagates_and_releases_holds(tmp_path: Path, reader: bool) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as staged:
        metadata = staged.metadata
    sentinel = RuntimeError("synthetic consumer refusal")
    with pytest.raises(RuntimeError) as failure:
        with store.hold(metadata) if reader else stage(store) as held:
            metadata = held.metadata
            raise sentinel
    assert failure.value is sentinel
    with pytest.raises(SnapshotContractError):
        held.assert_identity()
    with store.hold(metadata) as reopened:
        assert reopened.read_bytes(1000) == CONTENT


def test_scaled_payload_limit_exact_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, settings, clock = setup(tmp_path)
    monkeypatch.setattr(api(), "MAX_ARTIFACT_BYTES", 64)
    with stage(store, content=b"x" * 64) as held:
        assert held.read_bytes(64) == b"x" * 64
    before = stored_bytes(settings.report_root)
    with pytest.raises(SnapshotContractError) as failure:
        with stage(store, artifact_id="c" * 64, content=b"x" * 65):
            pytest.fail("oversize payload")
    assert failure.value.code == SafeCode.LIMIT_EXCEEDED
    assert stored_bytes(settings.report_root) == before


@pytest.mark.parametrize("slack", [-1, 0])
def test_aggregate_quota_includes_metadata_and_marker_before_writes(
    tmp_path: Path, slack: int
) -> None:
    calibration, settings, clock = setup(tmp_path / "calibration")
    with stage(calibration):
        pass
    exact = sum(len(data) for data in stored_bytes(settings.report_root).values())
    store, settings, clock = setup(tmp_path / "boundary")
    object.__setattr__(settings.policy, "max_source_bytes", 1)
    object.__setattr__(settings.policy, "max_storage_bytes", exact + slack)
    if slack < 0:
        with pytest.raises(SnapshotContractError) as failure:
            with stage(store):
                pytest.fail("metadata overhead exceeded quota")
        assert failure.value.code == SafeCode.LIMIT_EXCEEDED
        assert list(settings.report_root.iterdir()) == []
    else:
        with stage(store) as held:
            assert held.read_bytes(1000) == CONTENT
        assert sum(len(data) for data in stored_bytes(settings.report_root).values()) == exact


def test_physical_headroom_and_mid_archive_growth_fail_before_excess_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calibration, settings, clock = setup(tmp_path / "calibration")
    content = b"x" * 70000
    with stage(calibration, content=content):
        pass
    exact = sum(len(data) for data in stored_bytes(settings.report_root).values())
    store, settings, clock = setup(tmp_path / "physical", free_bytes=lambda _: exact - 1)
    object.__setattr__(settings.policy, "max_source_bytes", 1)
    with pytest.raises(SnapshotContractError):
        with stage(store, content=content):
            pytest.fail("insufficient physical reservation")
    assert list(settings.report_root.iterdir()) == []
    store, settings, clock = setup(tmp_path / "growth")
    object.__setattr__(settings.policy, "max_source_bytes", 1)
    object.__setattr__(settings.policy, "max_storage_bytes", exact)
    real = api()._Headroom.before_write

    def charge(reservation: Any, size: int) -> None:
        real(reservation, size)
        if size == 65536:
            (settings.backup_root / "synthetic-growth").write_bytes(b"x")

    monkeypatch.setattr(api()._Headroom, "before_write", charge)
    with pytest.raises(SnapshotContractError):
        with stage(store, content=content):
            pytest.fail("second chunk exceeded capacity")
    partials = list(settings.report_root.rglob("payload.bin"))
    assert len(partials) == 1 and partials[0].stat().st_size == 65536
    assert not list(settings.report_root.rglob("complete.json"))


@pytest.mark.parametrize("which", ["artifact", "reports", "storage"])
def test_native_ancestor_rename_is_prevented_or_detected(tmp_path: Path, which: str) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as staged:
        metadata = staged.metadata
    renamed = False
    try:
        with store.hold(metadata) as held:
            target = {
                "artifact": settings.report_root / metadata.object_key,
                "reports": settings.report_root,
                "storage": settings.storage_root,
            }[which]
            try:
                target.rename(target.with_name(target.name + ".withheld"))
            except PermissionError:
                held.assert_identity()
                return
            renamed = True
            target.mkdir()
            held.assert_identity()
    except SnapshotContractError:
        assert renamed
    else:
        pytest.fail("ancestor substitution was neither prevented nor detected")


def test_native_hardlinked_payload_is_not_authority(tmp_path: Path) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as staged:
        metadata = staged.metadata
    payload = settings.report_root / metadata.object_key / "payload.bin"
    os.link(payload, settings.backup_root / "synthetic-payload-link")
    with pytest.raises(SnapshotContractError):
        with store.hold(metadata):
            pytest.fail("multiply linked original accepted")


def test_reparse_fact_on_report_root_rejects_before_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, settings, clock = setup(tmp_path)
    original = Path.lstat

    class ReparseStat:
        st_file_attributes = 0x400

        def __init__(self, details: Any) -> None:
            self.details = details

        def __getattr__(self, name: str) -> Any:
            return getattr(self.details, name)

    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path, **kw: (
            ReparseStat(original(path, **kw))
            if path == settings.report_root
            else original(path, **kw)
        ),
    )
    with pytest.raises(SnapshotContractError):
        with stage(store):
            pytest.fail("reparse report root admitted")
    assert list(settings.report_root.iterdir()) == []


def test_retention_expiring_during_consumer_fails_on_exit(tmp_path: Path) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as staged:
        metadata = staged.metadata
    before = stored_bytes(settings.report_root)
    with pytest.raises(SnapshotContractError):
        with store.hold(metadata):
            clock[0] = NOW + timedelta(days=30)
    assert stored_bytes(settings.report_root) == before


def test_process_writer_lock_is_bounded_and_never_overwrites_inflight_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, settings, clock = setup(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = api()._write
    results: list[Any] = []
    failures: list[BaseException] = []

    def paused(path: Path, content: bytes, reservation: Any) -> None:
        if path.name == "payload.bin":
            entered.set()
            assert release.wait(8)
        original(path, content, reservation)

    def writer() -> None:
        try:
            with stage(store) as held:
                results.append(held.metadata)
        except BaseException as failure:
            failures.append(failure)

    monkeypatch.setattr(api(), "_write", paused)
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert entered.wait(8)
        with pytest.raises(SnapshotContractError) as failure:
            with stage(store):
                pytest.fail("concurrent inflight write admitted")
        assert failure.value.code == SafeCode.PUBLICATION_CONFLICT
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive() and failures == [] and len(results) == 1
    with store.hold(results[0]) as held:
        assert held.read_bytes(1000) == CONTENT


@pytest.mark.parametrize("consumer_failed", [False, True])
def test_native_close_fault_is_sanitized_without_replacing_consumer_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    consumer_failed: bool,
) -> None:
    store, settings, clock = setup(tmp_path)
    with stage(store) as staged:
        metadata = staged.metadata
    native = api()._open_executable_lease

    @contextmanager
    def close_fault(path: Path) -> Any:
        with native(path) as stream:
            try:
                yield stream
            finally:
                raise OSError("synthetic private close detail")

    monkeypatch.setattr(api(), "_open_executable_lease", close_fault)
    sentinel = RuntimeError("synthetic consumer refusal")
    if consumer_failed:
        with pytest.raises(RuntimeError) as failure:
            with store.hold(metadata):
                raise sentinel
        assert failure.value is sentinel
    else:
        with pytest.raises(SnapshotContractError) as failure:
            with store.hold(metadata):
                pass
        assert "synthetic private" not in str(failure.value)
