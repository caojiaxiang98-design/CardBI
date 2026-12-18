"""Aggregate-only real file reader; typed synthetic ACLs are not deployment proof."""

from dataclasses import replace
from datetime import timedelta
import importlib
import os
from pathlib import Path

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from tests.unit.local_validation.test_report_artifact_store import (
    CONTENT,
    NOW,
    facts,
    setup,
    stage,
    stored_bytes,
)


def reader(settings, **kwargs):
    module = importlib.import_module("cardbi.local_validation.report_artifact_store")
    config = importlib.import_module("cardbi.local_validation.settings")
    return module.ProtectedLocalReportArtifactReader(
        config.LocalReportReadSettings(settings.storage_root, settings.report_root),
        acl_reader=kwargs.pop("acl_reader", facts),
        clock=kwargs.pop("clock", lambda: NOW),
        **kwargs,
    )


def test_reader_opens_same_bytes_without_worker_settings_or_other_storage_roots(
    tmp_path: Path,
) -> None:
    store, settings, _ = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    # Empty synthetic Worker roots are removed to prove aggregate reads do not need them.
    for path in settings.storage_roots:
        if path != settings.report_root:
            path.rmdir()
    before = stored_bytes(settings.storage_root)
    aggregate = reader(settings)
    assert not hasattr(aggregate, "stage") and not hasattr(aggregate, "_free")
    assert not hasattr(aggregate, "settings")
    with aggregate.hold(metadata) as opened:
        assert opened.metadata == metadata and opened.read_bytes(len(CONTENT)) == CONTENT
    with pytest.raises(SnapshotContractError):
        opened.assert_identity()
    assert stored_bytes(settings.storage_root) == before


@pytest.mark.parametrize("case", ["metadata", "digest", "expiry", "acl"])
def test_reader_denies_same_authentication_failures_without_writes(
    tmp_path: Path, case: str
) -> None:
    store, settings, _ = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    kwargs = {}
    if case == "metadata":
        metadata = replace(metadata, owner_ref="different-actor")
    if case == "digest":
        path = settings.report_root / metadata.object_key / "payload.bin"
        path.write_bytes(b"x" * len(CONTENT))
    if case == "expiry":
        kwargs["clock"] = lambda: NOW + timedelta(days=30)
    if case == "acl":
        kwargs["acl_reader"] = lambda path: None
    before = stored_bytes(settings.report_root)
    with pytest.raises(SnapshotContractError):
        with reader(settings, **kwargs).hold(metadata):
            pytest.fail("invalid aggregate authority admitted")
    assert stored_bytes(settings.report_root) == before


def test_reader_rejects_full_worker_configuration(tmp_path: Path) -> None:
    store, settings, _ = setup(tmp_path)
    module = importlib.import_module("cardbi.local_validation.report_artifact_store")
    with pytest.raises(SnapshotContractError):
        module.ProtectedLocalReportArtifactReader(settings, acl_reader=facts)


def test_reader_normal_exit_checks_acl_and_preserves_consumer_error(tmp_path: Path) -> None:
    store, settings, _ = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    changed = [False]

    def acl(path):
        return None if changed[0] and path == settings.report_root else facts(path)

    aggregate = reader(settings, acl_reader=acl)
    with pytest.raises(SnapshotContractError):
        with aggregate.hold(metadata):
            changed[0] = True
    changed[0] = False
    sentinel = RuntimeError("synthetic consumer")
    with pytest.raises(RuntimeError) as caught:
        with aggregate.hold(metadata):
            changed[0] = True
            raise sentinel
    assert caught.value is sentinel


@pytest.mark.parametrize(
    "target", ["payload.bin", "metadata.json", "complete.json", "artifact", "reports", "storage"]
)
def test_reader_native_replacement_is_prevented_or_detected(tmp_path: Path, target: str) -> None:
    store, settings, _ = setup(tmp_path)
    with stage(store) as staged:
        metadata = staged.metadata
    object_path = settings.report_root / metadata.object_key
    target_path = {
        "artifact": object_path,
        "reports": settings.report_root,
        "storage": settings.storage_root,
    }.get(target, object_path / target)
    changed = False
    try:
        with reader(settings).hold(metadata) as held:
            try:
                target_path.rename(target_path.with_name(target_path.name + "-replaced"))
            except PermissionError:
                held.assert_identity()
                return
            changed = True
            held.assert_identity()
    except SnapshotContractError:
        assert changed
    else:
        pytest.fail("native replacement was not prevented or detected")


def test_reader_rejects_native_hardlink_without_repair(tmp_path: Path) -> None:
    store, settings, _ = setup(tmp_path)
    with stage(store) as held:
        metadata = held.metadata
    payload = settings.report_root / metadata.object_key / "payload.bin"
    os.link(payload, tmp_path / "synthetic-link")
    before = stored_bytes(settings.report_root)
    with pytest.raises(SnapshotContractError):
        with reader(settings).hold(metadata):
            pytest.fail("hardlinked aggregate artifact admitted")
    assert stored_bytes(settings.report_root) == before
