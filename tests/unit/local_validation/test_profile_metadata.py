"""Credential config contents are never opened, copied, parsed or hashed."""

from dataclasses import replace
import builtins
import io
import os
from pathlib import Path

import pytest

from cardbi.local_validation import storage
from cardbi.connector.smartbi.capability import SmartBiProfileMode
from tests.unit.connector.smartbi.test_profile import _synthetic_windows_acls
from tests.unit.local_validation.test_storage import synthetic_settings, safe_facts, abundant_space


@pytest.mark.skipif(os.name != "nt", reason="Windows native metadata reader")
@pytest.mark.parametrize("traversal", [False, True])
def test_personal_system_home_preflight_keeps_honest_owner_and_stable_generation(
    tmp_path: Path, monkeypatch, traversal: bool
) -> None:
    settings = synthetic_settings(tmp_path)
    observations = _synthetic_windows_acls(
        monkeypatch, settings.profile_root, owner_overrides={settings.profile_root: "S-1-5-18"}
    )
    if traversal:
        observations[str(settings.profile_root)] = (
            0x1000,
            (
                ("owner", 0x1F01FF, 0x3),
                ("S-1-5-18", 0x1F01FF, 0x3),
                ("S-1-5-32-544", 0x1F01FF, 0x3),
                ("S-1-15-3-65536-101-202-303-404-505-606-707-808", 0x100020, 0),
            ),
        )

    def reader(path: Path):
        return storage.read_local_acl(path) if path == settings.profile_root else safe_facts(path)

    first = storage.preflight_local(settings, acl_reader=reader, free_bytes=abundant_space)
    second = storage.preflight_local(settings, acl_reader=reader, free_bytes=abundant_space)
    assert first.local_ready and not first.source_ready and not first.login_verified
    assert first.binding_generation == second.binding_generation
    evidence = reader(settings.profile_root)
    assert evidence is not None and evidence.owner_is_current is False
    with pytest.raises(storage.LocalStorageError):
        storage._require_acl(settings.profile_root, reader)


@pytest.mark.parametrize("target", ["managed-home", "profile", "config", "artifact", "storage"])
def test_traversal_capability_is_only_accepted_at_personal_home(tmp_path: Path, target: str):
    settings = synthetic_settings(tmp_path)
    if target == "managed-home":
        settings = replace(settings, profile_mode=SmartBiProfileMode.MANAGED_SERVICE)
    target_path = {
        "managed-home": settings.profile_root,
        "profile": settings.profile_root / ".smartbiaic",
        "config": settings.profile_root / ".smartbiaic" / "config.json",
        "artifact": settings.executable,
        "storage": settings.storage_root,
    }[target]

    def reader(path: Path):
        return replace(
            safe_facts(path),
            protected=True,
            home_traversal_grants=(
                (("S-1-15-3-65536-101-202-303-404-505-606-707-808", 0x100020, 0),)
                if path == target_path
                else ()
            ),
        )

    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=reader, free_bytes=abundant_space)


@pytest.mark.parametrize(
    "target", ["profile", "config", "executable", "capability", "storage", "temp"]
)
def test_system_owner_exception_does_not_extend_beyond_home(tmp_path: Path, target: str) -> None:
    settings = synthetic_settings(tmp_path)
    paths = {
        "profile": settings.profile_root / ".smartbiaic",
        "config": settings.profile_root / ".smartbiaic" / "config.json",
        "executable": settings.executable,
        "capability": settings.capability_profile_path,
        "storage": settings.storage_root,
        "temp": settings.temp_root,
    }

    def reader(path: Path):
        facts = safe_facts(path)
        return (
            replace(facts, owner_is_current=False, ownership=storage.AclOwnership.TRUSTED_SYSTEM)
            if path in (settings.profile_root, paths[target])
            else facts
        )

    with pytest.raises(storage.LocalStorageError, match="^LOCAL_STORAGE_UNSAFE$"):
        storage.preflight_local(settings, acl_reader=reader, free_bytes=abundant_space)


@pytest.mark.parametrize("defect", ["managed", "writer", "unreadable", "unknown", "contradiction"])
def test_system_home_still_rejects_unsafe_or_inconsistent_evidence(tmp_path: Path, defect: str):
    settings = synthetic_settings(tmp_path)
    if defect == "managed":
        settings = replace(settings, profile_mode=SmartBiProfileMode.MANAGED_SERVICE)

    def reader(path: Path):
        facts = replace(safe_facts(path), protected=True)
        if path != settings.profile_root:
            return facts
        return replace(
            facts,
            owner_is_current=defect == "contradiction",
            ownership=(
                storage.AclOwnership.CURRENT
                if defect == "unknown"
                else storage.AclOwnership.TRUSTED_SYSTEM
            ),
            untrusted_writers=defect == "writer",
            owner_can_read=defect != "unreadable",
        )

    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=reader, free_bytes=abundant_space)


@pytest.mark.parametrize("change", ["owner", "acl", "traversal"])
def test_system_home_drift_invalidates_lease_and_changes_generation(tmp_path: Path, change: str):
    settings = synthetic_settings(tmp_path)
    changed = False

    def reader(path: Path):
        facts = safe_facts(path)
        if path != settings.profile_root:
            return facts
        current = changed and change == "owner"
        return replace(
            facts,
            owner_is_current=current,
            ownership=storage.AclOwnership.CURRENT
            if current
            else storage.AclOwnership.TRUSTED_SYSTEM,
            acl_sha256="d" * 64 if changed and change == "acl" else "c" * 64,
            home_traversal_grants=(
                (("S-1-15-3-65536-101-202", 0x20, 0),) if changed and change == "traversal" else ()
            ),
        )

    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_profile(settings, acl_reader=reader) as lease:
            generation = lease.binding_generation
            changed = True
            lease.assert_identity()
    with storage.hold_local_profile(settings, acl_reader=reader) as lease:
        assert lease.binding_generation != generation


def test_profile_never_open_sentinel_and_metadata_generation(tmp_path: Path, monkeypatch) -> None:
    settings = synthetic_settings(tmp_path)
    config = settings.profile_root / ".smartbiaic" / "config.json"
    original_os_open, original_open, original_io_open = os.open, builtins.open, io.open

    def forbid_config(fn):
        def wrapped(file, *args, **kwargs):
            if not isinstance(file, int) and Path(file) == config:
                pytest.fail("profile raw content opened")
            return fn(file, *args, **kwargs)

        return wrapped

    monkeypatch.setattr(os, "open", forbid_config(original_os_open))
    monkeypatch.setattr(builtins, "open", forbid_config(original_open))
    monkeypatch.setattr(io, "open", forbid_config(original_io_open))
    with storage.hold_local_profile(settings, acl_reader=safe_facts) as lease:
        first = lease.binding_generation
        assert lease.account_key == "cardbi-v220"
        lease.assert_identity()
        assert str(config) not in repr(lease)
    details = config.stat()
    os.utime(config, ns=(details.st_atime_ns, details.st_mtime_ns + 10000000))
    with storage.hold_local_profile(settings, acl_reader=safe_facts) as lease:
        assert lease.binding_generation != first
    result = storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)
    assert not result.login_verified


def test_config_metadata_drift_invalidates_active_lease(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    config = settings.profile_root / ".smartbiaic" / "config.json"
    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_profile(settings, acl_reader=safe_facts) as lease:
            details = config.stat()
            os.utime(config, ns=(details.st_atime_ns, details.st_mtime_ns + 10000000))
            lease.assert_identity()


def test_profile_file_replacement_invalidates_active_lease(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    config = settings.profile_root / ".smartbiaic" / "config.json"
    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_profile(settings, acl_reader=safe_facts) as lease:
            config.unlink()
            config.write_bytes(b"different synthetic object")
            lease.assert_identity()


def test_acl_drift_invalidates_active_lease(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    state = {"changed": False}

    def reader(path: Path):
        return replace(safe_facts(path), acl_sha256=("d" if state["changed"] else "c") * 64)

    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_profile(settings, acl_reader=reader) as lease:
            state["changed"] = True
            lease.assert_identity()


def test_native_windows_directory_handle_prevents_profile_replacement(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows non-delete-share handle semantics")
    settings = synthetic_settings(tmp_path)
    with storage.hold_local_profile(settings, acl_reader=safe_facts) as lease:
        with pytest.raises(OSError):
            settings.profile_root.rename(tmp_path / "replacement")
        lease.assert_identity()


def test_native_windows_artifact_hold_denies_writes_and_replacement(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows held file semantics")
    settings = synthetic_settings(tmp_path)
    with storage.hold_local_profile(settings, acl_reader=safe_facts) as lease:
        with pytest.raises(OSError):
            settings.executable.write_bytes(b"changed")
        with pytest.raises(OSError):
            settings.executable.rename(settings.executable.with_suffix(".old"))
        lease.assert_identity()


def test_closed_profile_lease_cannot_revalidate(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    with storage.hold_local_profile(settings, acl_reader=safe_facts) as lease:
        pass
    with pytest.raises(storage.LocalStorageError):
        lease.assert_identity()


def test_lease_account_alias_cannot_be_changed(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    with storage.hold_local_profile(settings, acl_reader=safe_facts) as lease:
        with pytest.raises(AttributeError):
            lease.account_key = "default"
