"""Held synthetic objects, negative ACL facts, quotas and source-free readiness."""

from dataclasses import replace
import hashlib
import os
from pathlib import Path

import pytest

from cardbi.local_validation import storage
from cardbi.local_validation.settings import LocalSettings
from tests.unit.local_validation.test_settings import environment

CAPABILITY = (
    b'{"schemaVersion":1,"profileId":"smartbi-native-query-v1",'
    b'"commandContract":"business-view-query-v1","resultContract":"native-ok-data-meta-v1",'
    b'"fullExportContract":"explicit-limit-zero-v1",'
    b'"encodingContract":"exact-card-order2-header-detect-v1",'
    b'"profileContract":"cli-existing-encrypted-profile-v1"}\n'
)


def synthetic_settings(root: Path) -> LocalSettings:
    env = environment(root)
    (root / "bin").mkdir()
    (root / "bin" / "synthetic.exe").write_bytes(b"synthetic non-executable artifact")
    (root / "bin" / "capability.json").write_bytes(CAPABILITY)
    (root / "home" / ".smartbiaic").mkdir(parents=True)
    (root / "home" / ".smartbiaic" / "config.json").write_bytes(b"NEVER OPEN SYNTHETIC")
    for name in ("evidence", "staging", "temp", "reports", "backups"):
        (root / "storage" / name).mkdir(parents=True)
    env["CARDBI_LOCAL_EXECUTABLE_SHA256"] = hashlib.sha256(
        b"synthetic non-executable artifact"
    ).hexdigest()
    env["CARDBI_LOCAL_CAPABILITY_SHA256"] = hashlib.sha256(CAPABILITY).hexdigest()
    return LocalSettings.from_env(env)


def safe_facts(path: Path) -> storage.LocalAclEvidence:
    details = path.lstat()
    return storage.LocalAclEvidence(
        object_identity=(details.st_dev, details.st_ino),
        owner_is_current=True,
        owner_can_read=True,
        untrusted_writers=False,
        protected=False,
        acl_sha256="c" * 64,
    )


def abundant_space(_path: Path) -> int:
    return 20 * 1024**3


def _scratch_limit(monkeypatch, settings, remaining):
    """Tiny synthetic headroom, no giant files or changed policy."""
    outside = settings.policy.max_storage_bytes - remaining
    monkeypatch.setattr(
        storage,
        "_scratch_external_usage",
        lambda s, r, excluded: outside,
    )


def test_scratch_admits_exact_bytes_before_effect_and_never_refunds_unlinked_or_partial(
    tmp_path, monkeypatch
):
    settings = synthetic_settings(tmp_path)
    _scratch_limit(monkeypatch, settings, 10)
    assert hasattr(storage, "hold_local_scratch_capacity"), "scratch admission missing"
    with storage.hold_local_scratch_capacity(
        settings, acl_reader=safe_facts, free_bytes=abundant_space
    ) as guard:
        path = guard.work_root / "owned.bin"
        guard.before_write(6)
        path.write_bytes(b"123")  # A failed/partial write may consume fewer admitted bytes.
        path.unlink()  # Named usage falls, but pending/unlinked bytes must not be refunded.
        guard.before_write(4)
        with pytest.raises(storage.LocalStorageError, match="LOCAL_STORAGE_LIMIT_EXCEEDED"):
            guard.before_write(1)
        with storage.hold_local_scratch_capacity(
            settings, acl_reader=safe_facts, free_bytes=abundant_space
        ) as other:
            assert other.work_root != guard.work_root
            with pytest.raises(storage.LocalStorageError, match="LOCAL_STORAGE_LIMIT_EXCEEDED"):
                other.before_write(1)
    assert not guard.work_root.exists()
    with pytest.raises(storage.LocalStorageError):
        guard.before_write(1)
    with storage.hold_local_scratch_capacity(
        settings, acl_reader=safe_facts, free_bytes=abundant_space
    ) as fresh:
        fresh.before_write(10)


def test_scratch_physical_headroom_and_no_foreign_growth_credit(tmp_path, monkeypatch):
    settings = synthetic_settings(tmp_path)
    available = settings.policy.max_source_bytes + 5
    with storage.hold_local_scratch_capacity(
        settings, acl_reader=safe_facts, free_bytes=lambda p: available
    ) as guard:
        guard.before_write(5)
        with pytest.raises(storage.LocalStorageError, match="LOCAL_STORAGE_LIMIT_EXCEEDED"):
            guard.before_write(1)
    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_scratch_capacity(
            settings, acl_reader=safe_facts, free_bytes=abundant_space
        ) as guard:
            (guard.work_root / "unadmitted.bin").write_bytes(b"foreign-growth")
            guard.assert_capacity()


def test_scratch_visible_bytes_not_double_counted_and_no_per_row_root_walk(tmp_path, monkeypatch):
    settings = synthetic_settings(tmp_path)
    _scratch_limit(monkeypatch, settings, 10)
    usage = storage._scratch_external_usage
    calls = []

    def counted(s, r, excluded):
        calls.append(True)
        return usage(s, r, excluded)

    monkeypatch.setattr(storage, "_scratch_external_usage", counted)
    with storage.hold_local_scratch_capacity(
        settings, acl_reader=safe_facts, free_bytes=abundant_space
    ) as guard:
        path = guard.work_root / "small.csv"
        with path.open("wb") as stream:
            for _ in range(10):
                guard.before_write(1)
                stream.write(b"x")
                stream.flush()
        assert len(calls) == 2  # enter + one bounded credit refill, not ten row walks
        guard.assert_capacity()
        assert path.stat().st_size == 10
    assert not guard.work_root.exists()


def test_scratch_acl_revocation_and_unknown_free_evidence_fail_closed(tmp_path):
    settings = synthetic_settings(tmp_path)
    revoked = False

    def reader(path):
        return replace(safe_facts(path), untrusted_writers=revoked)

    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_scratch_capacity(
            settings, acl_reader=reader, free_bytes=abundant_space
        ) as guard:
            revoked = True
            guard.assert_capacity()
    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_scratch_capacity(
            settings, acl_reader=safe_facts, free_bytes=lambda p: True
        ):
            pytest.fail("unknown physical evidence accepted")


def test_scratch_never_subtracts_later_owned_growth_from_earlier_root_sample(tmp_path, monkeypatch):
    settings = synthetic_settings(tmp_path)
    _scratch_limit(monkeypatch, settings, 10)
    with storage.hold_local_scratch_capacity(
        settings, acl_reader=safe_facts, free_bytes=abundant_space
    ) as first:
        first.before_write(10)  # Buffered or unlinked: all ten bytes already admitted.
        usage = storage._storage_usage
        samples = []

        def earlier_root_sample(s, r):
            sampled = usage(s, r)
            samples.append(True)
            if len(samples) == 2:
                (first.work_root / "newly-flushed.bin").write_bytes(b"123456")
            return sampled

        monkeypatch.setattr(storage, "_storage_usage", earlier_root_sample)
        with storage.hold_local_scratch_capacity(
            settings, acl_reader=safe_facts, free_bytes=abundant_space
        ) as other:
            with pytest.raises(storage.LocalStorageError, match="LOCAL_STORAGE_LIMIT_EXCEEDED"):
                other.before_write(6)


def test_preflight_is_source_free_and_does_not_create_any_files(
    tmp_path: Path, monkeypatch
) -> None:
    settings = synthetic_settings(tmp_path)
    before = set(tmp_path.rglob("*"))
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("source invocation"))
    result = storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)
    assert result.local_ready is True
    assert result.source_ready is False
    assert result.login_verified is False
    assert len(result.binding_generation) == 64
    assert set(tmp_path.rglob("*")) == before
    assert str(tmp_path) not in repr(result)


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner_is_current", False),
        ("owner_can_read", False),
        ("untrusted_writers", True),
        ("object_identity", (0, 0)),
    ],
)
def test_acl_facts_fail_closed(tmp_path: Path, field: str, value: object) -> None:
    settings = synthetic_settings(tmp_path)

    def reader(path: Path):
        return replace(safe_facts(path), **{field: value})

    with pytest.raises(storage.LocalStorageError) as error:
        storage.preflight_local(settings, acl_reader=reader, free_bytes=abundant_space)
    assert str(tmp_path) not in str(error.value)


def test_missing_acl_evidence_is_not_a_default_true(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=lambda _p: None, free_bytes=abundant_space)


def test_managed_policy_requires_protected_dacl(tmp_path: Path) -> None:
    from cardbi.connector.smartbi.capability import SmartBiProfileMode

    settings = replace(
        synthetic_settings(tmp_path), profile_mode=SmartBiProfileMode.MANAGED_SERVICE
    )
    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_profile(settings, acl_reader=safe_facts):
            pass


def test_missing_roots_are_deployment_prerequisites(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    settings.backup_root.rmdir()
    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)
    assert not settings.backup_root.exists()


@pytest.mark.parametrize("available", [0, 268435455])
def test_low_disk_space_rejects_before_output_creation(tmp_path: Path, available: int) -> None:
    settings = synthetic_settings(tmp_path)
    with pytest.raises(storage.LocalStorageError):
        with storage.reserve_local_output(
            "attempt-1", settings, acl_reader=safe_facts, free_bytes=lambda _p: available
        ):
            pytest.fail("insufficient disk accepted")
    assert list(settings.temp_root.iterdir()) == []


@pytest.mark.parametrize(
    "attempt", ["../escape", "a/b", "a\\b", "C:evil", ".", "..", "CON", "a:", "a."]
)
def test_path_traversal_and_windows_aliases_are_rejected(tmp_path: Path, attempt: str) -> None:
    settings = synthetic_settings(tmp_path)
    with pytest.raises(storage.LocalStorageError):
        with storage.reserve_local_output(
            attempt, settings, acl_reader=safe_facts, free_bytes=abundant_space
        ):
            pytest.fail("unsafe key accepted")


def test_output_exclusive_held_identity_and_boundary_size(tmp_path: Path, monkeypatch) -> None:
    settings = synthetic_settings(tmp_path)
    with storage.reserve_local_output(
        "attempt-1", settings, acl_reader=safe_facts, free_bytes=abundant_space
    ) as lease:
        assert lease.path.parent == settings.temp_root
        _file_size_fact(monkeypatch, lease.descriptor, 268435456)
        lease.assert_identity()
        with pytest.raises(storage.LocalStorageError):
            with storage.reserve_local_output(
                "attempt-1", settings, acl_reader=safe_facts, free_bytes=abundant_space
            ):
                pytest.fail("collision accepted")
        assert str(tmp_path) not in repr(lease)
    with pytest.raises(storage.LocalStorageError):
        lease.assert_identity()


def test_output_over_source_quota_is_rejected(tmp_path: Path, monkeypatch) -> None:
    settings = synthetic_settings(tmp_path)
    with pytest.raises(storage.LocalStorageError):
        with storage.reserve_local_output(
            "attempt-1", settings, acl_reader=safe_facts, free_bytes=abundant_space
        ) as lease:
            _file_size_fact(monkeypatch, lease.descriptor, 268435457)


def _file_size_fact(monkeypatch, descriptor: int, size: int) -> None:
    """Inject size metadata without allocating hundreds of MiB in unit fixtures."""
    original = os.fstat

    class SizedStat:
        st_size = size

        def __init__(self, details):
            self.details = details

        def __getattr__(self, name):
            return getattr(self.details, name)

    monkeypatch.setattr(
        os, "fstat", lambda fd: SizedStat(original(fd)) if fd == descriptor else original(fd)
    )


def test_total_storage_reservation_includes_full_source_budget(tmp_path: Path, monkeypatch) -> None:
    settings = synthetic_settings(tmp_path)
    huge = settings.evidence_root / "synthetic.bin"
    huge.write_bytes(b"synthetic size evidence")
    original = Path.lstat

    class LargeStat:
        st_size = 10737418240 - 268435456 + 1

        def __init__(self, details):
            self.details = details

        def __getattr__(self, name):
            return getattr(self.details, name)

    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path, **kw: (
            LargeStat(original(path, **kw)) if path == huge else original(path, **kw)
        ),
    )
    with pytest.raises(storage.LocalStorageError):
        with storage.reserve_local_output(
            "attempt-1", settings, acl_reader=safe_facts, free_bytes=abundant_space
        ):
            pytest.fail("storage quota exceeded")


@pytest.mark.parametrize("quota, admitted", [(143, False), (144, True)])
def test_capacity_reservation_tracks_two_csv_slots_and_metadata_at_small_boundary(
    tmp_path: Path,
    quota: int,
    admitted: bool,
) -> None:
    settings = synthetic_settings(tmp_path)
    object.__setattr__(settings.policy, "max_source_bytes", 64)
    object.__setattr__(settings.policy, "max_storage_bytes", quota)
    assert hasattr(storage, "reserve_local_capacity"), "retained-copy reservation missing"
    if not admitted:
        with pytest.raises(storage.LocalStorageError):
            with storage.reserve_local_capacity(
                settings,
                reserve_bytes=144,
                acl_reader=safe_facts,
                free_bytes=abundant_space,
            ):
                pytest.fail("both copies and metadata did not fit")
        assert list(settings.temp_root.iterdir()) == []
        return
    with storage.reserve_local_capacity(
        settings,
        reserve_bytes=144,
        acl_reader=safe_facts,
        free_bytes=abundant_space,
    ) as capacity:
        with storage.reserve_local_output(
            "small",
            settings,
            acl_reader=safe_facts,
            free_bytes=abundant_space,
        ) as output:
            capacity.bind_output(output)
            output.path.write_bytes(b"t" * 64)
            capacity.before_write(64)
            (settings.evidence_root / "original.csv").write_bytes(b"r" * 64)
            capacity.before_write(16)
            (settings.evidence_root / "record.json").write_bytes(b"m" * 16)
            with pytest.raises(storage.LocalStorageError):
                capacity.before_write(1)
        capacity.assert_capacity()
    with pytest.raises(storage.LocalStorageError):
        capacity.before_write(0)
    assert sum(p.stat().st_size for p in settings.storage_root.rglob("*") if p.is_file()) == 144


def test_capacity_reservation_detects_competing_growth_and_insufficient_physical_space(
    tmp_path: Path,
) -> None:
    settings = synthetic_settings(tmp_path)
    object.__setattr__(settings.policy, "max_source_bytes", 64)
    object.__setattr__(settings.policy, "max_storage_bytes", 144)
    assert hasattr(storage, "reserve_local_capacity"), "retained-copy reservation missing"
    with pytest.raises(storage.LocalStorageError):
        with storage.reserve_local_capacity(
            settings,
            reserve_bytes=144,
            acl_reader=safe_facts,
            free_bytes=lambda _: 143,
        ):
            pytest.fail("physical headroom smaller than reservation")
    with pytest.raises(storage.LocalStorageError):
        with storage.reserve_local_capacity(
            settings,
            reserve_bytes=144,
            acl_reader=safe_facts,
            free_bytes=abundant_space,
        ) as capacity:
            with storage.reserve_local_output(
                "small",
                settings,
                acl_reader=safe_facts,
                free_bytes=abundant_space,
            ) as output:
                capacity.bind_output(output)
                (settings.backup_root / "retained-growth").write_bytes(b"x")
                capacity.before_write(64)
                pytest.fail("archive write exceeded held aggregate headroom")
    assert (settings.backup_root / "retained-growth").read_bytes() == b"x"
    assert not (settings.evidence_root / "original.csv").exists()


def test_unchanged_metadata_produces_stable_binding_generation(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    first = storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)
    second = storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)
    assert first.binding_generation == second.binding_generation


def test_artifact_drift_and_generation_change(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    first = storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)
    changed = storage.preflight_local(
        replace(settings, binding_generation="generation-2"),
        acl_reader=safe_facts,
        free_bytes=abundant_space,
    )
    assert first.binding_generation != changed.binding_generation
    settings.executable.write_bytes(b"replaced artifact")
    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)


def test_reparse_fact_rejected_without_following_target(tmp_path: Path, monkeypatch) -> None:
    settings = synthetic_settings(tmp_path)
    original = Path.lstat

    class Reparse:
        st_file_attributes = 0x400
        st_mode = 0o40700

    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path, **kw: Reparse() if path == settings.temp_root else original(path, **kw),
    )
    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)


def test_native_acl_reader_on_new_synthetic_directory_only(tmp_path: Path) -> None:
    evidence = storage.read_local_acl(tmp_path)
    print(
        "NATIVE_SYNTHETIC_ACL="
        + (
            "unavailable-fail-closed"
            if evidence is None
            else ("protected" if evidence.protected else "safe-inherited")
        )
    )
    if evidence is not None:
        assert evidence.object_identity == (tmp_path.stat().st_dev, tmp_path.stat().st_ino)
        assert evidence.owner_is_current
        assert not evidence.untrusted_writers
        assert len(evidence.acl_sha256) == 64
    else:
        with pytest.raises(storage.LocalStorageError):
            storage._require_acl(tmp_path, storage.read_local_acl)


def test_native_default_rejects_unavailable_acl_not_injected_true(
    tmp_path: Path, monkeypatch
) -> None:
    if os.name != "nt":
        pytest.skip("Windows DACL reader")
    settings = synthetic_settings(tmp_path)
    monkeypatch.setattr(storage, "_read_windows_acl", lambda _p: None)
    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_profile(settings):
            pytest.fail("unavailable native ACL accepted")


def test_output_named_replacement_is_detected(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    replaced = False
    try:
        with storage.reserve_local_output(
            "attempt-1", settings, acl_reader=safe_facts, free_bytes=abundant_space
        ) as lease:
            try:
                lease.path.rename(lease.path.with_suffix(".old"))
            except PermissionError:
                # Native Windows CRT may deny replacement before identity check.
                lease.assert_identity()
                return
            lease.path.write_bytes(b"replacement synthetic")
            replaced = True
            lease.assert_identity()
    except storage.LocalStorageError:
        assert replaced
    else:
        pytest.fail("replacement was neither prevented nor detected")


def test_hardlinked_profile_config_is_rejected(tmp_path: Path, monkeypatch) -> None:
    settings = synthetic_settings(tmp_path)
    config = settings.profile_root / ".smartbiaic" / "config.json"
    original = Path.lstat

    class LinkedStat:
        st_nlink = 2

        def __init__(self, details):
            self.details = details

        def __getattr__(self, name):
            return getattr(self.details, name)

    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path, **kw: (
            LinkedStat(original(path, **kw)) if path == config else original(path, **kw)
        ),
    )
    with pytest.raises(storage.LocalStorageError):
        with storage.hold_local_profile(settings, acl_reader=safe_facts):
            pytest.fail("hardlinked profile accepted")


def test_output_hardlink_added_during_hold_is_rejected(tmp_path: Path, monkeypatch) -> None:
    settings = synthetic_settings(tmp_path)
    with pytest.raises(storage.LocalStorageError):
        with storage.reserve_local_output(
            "attempt-1", settings, acl_reader=safe_facts, free_bytes=abundant_space
        ) as lease:
            original = Path.lstat

            class LinkedStat:
                st_nlink = 2

                def __init__(self, details):
                    self.details = details

                def __getattr__(self, name):
                    return getattr(self.details, name)

            monkeypatch.setattr(
                Path,
                "lstat",
                lambda path, **kw: (
                    LinkedStat(original(path, **kw)) if path == lease.path else original(path, **kw)
                ),
            )
            lease.assert_identity()


def test_free_space_evidence_rejects_bool_not_integer(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=lambda _p: True)


def test_nested_symlink_facts_in_storage_are_rejected(tmp_path: Path, monkeypatch) -> None:
    settings = synthetic_settings(tmp_path)
    linked = settings.evidence_root / "link"
    linked.write_bytes(b"synthetic")
    original = Path.lstat

    class LinkStat:
        st_file_attributes = 0x400
        st_mode = 0o120700

    monkeypatch.setattr(
        Path, "lstat", lambda p, **kw: LinkStat() if p == linked else original(p, **kw)
    )
    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)


def test_capability_must_be_approved_canonical_contract(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    settings.capability_profile_path.write_bytes(b'{"unapproved":true}')
    settings = replace(
        settings, capability_profile_sha256=hashlib.sha256(b'{"unapproved":true}').hexdigest()
    )
    with pytest.raises(storage.LocalStorageError):
        storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=abundant_space)


def test_reader_exceptions_and_free_space_errors_are_sanitized(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)

    def bad_reader(_p):
        raise RuntimeError("password https://secret.invalid/ personal/path")

    with pytest.raises(storage.LocalStorageError) as error:
        storage.preflight_local(settings, acl_reader=bad_reader, free_bytes=abundant_space)
    assert str(error.value) == "LOCAL_STORAGE_UNSAFE"
    with pytest.raises(storage.LocalStorageError) as error:
        storage.preflight_local(settings, acl_reader=safe_facts, free_bytes=bad_reader)
    assert str(error.value) == "LOCAL_STORAGE_UNSAFE"


def test_quota_error_retains_closed_limit_category(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    with pytest.raises(storage.LocalStorageError) as error:
        with storage.reserve_local_output(
            "attempt-1", settings, acl_reader=safe_facts, free_bytes=lambda _p: 0
        ):
            pytest.fail("low capacity accepted")
    assert str(error.value) == "LOCAL_STORAGE_LIMIT_EXCEEDED"


def test_managed_profile_accepts_attested_protected_dacl(tmp_path: Path) -> None:
    from cardbi.connector.smartbi.capability import SmartBiProfileMode

    settings = replace(
        synthetic_settings(tmp_path), profile_mode=SmartBiProfileMode.MANAGED_SERVICE
    )

    def protected(path):
        return replace(safe_facts(path), protected=True)

    with storage.hold_local_profile(settings, acl_reader=protected) as lease:
        lease.assert_identity()


def test_output_lease_exposes_original_reserved_object_for_existing_parser(tmp_path: Path) -> None:
    settings = synthetic_settings(tmp_path)
    with storage.reserve_local_output(
        "attempt-1", settings, acl_reader=safe_facts, free_bytes=abundant_space
    ) as lease:
        borrowed = lease.reserved_output
        assert borrowed.descriptor == lease.descriptor
        assert borrowed.path == lease.path
        os.write(borrowed.descriptor, b"synthetic original bytes")
        os.lseek(lease.descriptor, 0, os.SEEK_SET)
        assert os.read(lease.descriptor, 64) == b"synthetic original bytes"
    with pytest.raises(storage.LocalStorageError):
        _ = lease.reserved_output
