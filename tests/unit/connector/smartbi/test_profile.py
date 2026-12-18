"""Existing profile validation never opens SmartBI's configuration file."""

import ctypes
import secrets
import traceback
from pathlib import Path

import pytest

import cardbi.connector.smartbi.profile as profile_module
from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding


class _NativeCall:
    """Callable native boundary double with ctypes signature attributes."""

    def __init__(self, call):
        self.call = call

    def __call__(self, *args):
        return self.call(*args)


def _synthetic_windows_acls(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    file_control: int = 0x400,
    file_aces: tuple[tuple[str, int, int], ...] = (("owner", 0x1F01FF, 0x10),),
    parent_control: int = 0x1000,
    parent_flags: int = 0x3,
    parent_aces: tuple[tuple[str, int, int], ...] | None = None,
    file_owner: bool = True,
    file_ace_type: int = 0,
    unavailable: bool = False,
    owner_overrides: dict[Path, str] | None = None,
) -> dict:
    """Inject security-descriptor observations, retaining the real ACL policy."""
    profile = root / ".smartbiaic"
    config = profile / "config.json"
    observations = {
        str(root): (0x1000, (("owner", 0x1F01FF, 0x3),)),
        str(profile): (
            parent_control,
            parent_aces if parent_aces is not None else (("owner", 0x1F01FF, parent_flags),),
        ),
        str(config): (file_control, file_aces),
    }
    buffers: list[ctypes.Array] = []
    acls: dict[int, list[int]] = {}
    controls: dict[int, int] = {}
    sids = {1: "owner", 2: "S-1-1-0"}

    def security_info(path, _kind, _info, owner, _group, dacl, _sacl, descriptor):
        if unavailable and path == str(config):
            return 5
        control, entries = observations[path]
        acl = ctypes.create_string_buffer(8)
        buffers.append(acl)
        address = ctypes.addressof(acl)
        ctypes.c_ushort.from_address(address + 4).value = len(entries)
        acls[address] = []
        controls[address] = control
        for trustee, mask, flags in entries:
            ace = ctypes.create_string_buffer(12)
            buffers.append(ace)
            ace_address = ctypes.addressof(ace)
            ctypes.c_ubyte.from_address(ace_address).value = (
                file_ace_type if path == str(config) else 0
            )
            ctypes.c_ubyte.from_address(ace_address + 1).value = flags
            ctypes.c_ushort.from_address(ace_address + 2).value = 12
            ctypes.c_uint32.from_address(ace_address + 4).value = mask
            sids[ace_address + 8] = trustee
            acls[address].append(ace_address)
        ctypes.cast(owner, ctypes.POINTER(ctypes.c_void_p))[0] = (
            2 if path == str(config) and not file_owner else 1
        )
        if owner_overrides and Path(path) in owner_overrides:
            sids[10] = owner_overrides[Path(path)]
            ctypes.cast(owner, ctypes.POINTER(ctypes.c_void_p))[0] = 10
        ctypes.cast(dacl, ctypes.POINTER(ctypes.c_void_p))[0] = address
        ctypes.cast(descriptor, ctypes.POINTER(ctypes.c_void_p))[0] = address
        return 0

    def control_info(descriptor, control, revision):
        ctypes.cast(control, ctypes.POINTER(ctypes.c_ushort))[0] = controls[descriptor.value]
        ctypes.cast(revision, ctypes.POINTER(ctypes.c_ulong))[0] = 1
        return True

    def get_ace(dacl, index, ace):
        ctypes.cast(ace, ctypes.POINTER(ctypes.c_void_p))[0] = acls[dacl.value][index]
        return True

    def open_token(_process, _access, token):
        ctypes.cast(token, ctypes.POINTER(ctypes.c_void_p))[0] = 3
        return True

    def token_info(_token, _kind, buffer, _size, needed):
        ctypes.cast(needed, ctypes.POINTER(ctypes.c_ulong))[0] = 16
        if buffer is None:
            return False
        ctypes.c_void_p.from_buffer(buffer).value = 1
        return True

    def equal_sid(left, right):
        left = left.value if isinstance(left, ctypes.c_void_p) else left
        return sids[left] == sids[right]

    def sid_text(sid, pointer):
        text_buffer = ctypes.create_unicode_buffer(sids[sid])
        buffers.append(text_buffer)
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(text_buffer)
        return True

    class NativeApi:
        pass

    native = NativeApi()
    for name, call in {
        "GetNamedSecurityInfoW": security_info,
        "GetSecurityDescriptorControl": control_info,
        "GetAce": get_ace,
        "OpenProcessToken": open_token,
        "GetTokenInformation": token_info,
        "EqualSid": equal_sid,
        "ConvertSidToStringSidW": sid_text,
        "GetCurrentProcess": lambda: 4,
        "CloseHandle": lambda _: True,
        "LocalFree": lambda _: None,
    }.items():
        setattr(native, name, _NativeCall(call))

    class NativeCtypes:
        def __getattr__(self, name):
            if name == "WinDLL":
                return lambda *_, **__: native
            return getattr(ctypes, name)

    monkeypatch.setattr(profile_module, "ctypes", NativeCtypes())
    monkeypatch.setattr(
        profile_module, "_default_acl_verifier", profile_module._windows_acl_verifier
    )
    monkeypatch.setattr(
        profile_module,
        "_default_config_acl_verifier",
        lambda path, parent: profile_module._windows_config_acl_verifier(path, parent),
        raising=False,
    )
    return observations


def test_system_owner_is_distinct_evidence_but_strict_verifiers_reject_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _profile(tmp_path)
    config = root / ".smartbiaic" / "config.json"
    _synthetic_windows_acls(
        monkeypatch, root, owner_overrides={root: "S-1-5-18", config: "S-1-5-18"}
    )
    evidence = profile_module._read_windows_acl(root)
    assert evidence is not None, "trusted SYSTEM ownership needs explicit evidence"
    assert evidence.ownership is profile_module.AclOwnership.TRUSTED_SYSTEM
    assert not profile_module._windows_acl_verifier(root)
    assert not profile_module._windows_config_acl_verifier(config, config.parent)


@pytest.mark.parametrize("owner_sid", ["S-1-5-32-544", "S-1-1-0", "S-1-5-21-unknown"])
def test_other_noncurrent_owners_remain_untrusted(monkeypatch, tmp_path, owner_sid):
    root = _profile(tmp_path)
    _synthetic_windows_acls(monkeypatch, root, owner_overrides={root: owner_sid})
    assert profile_module._read_windows_acl(root) is None


@pytest.mark.parametrize("mask", [0x120089, 0x1F01FF])
def test_system_owned_home_with_unknown_trustee_remains_untrusted(monkeypatch, tmp_path, mask):
    root = _profile(tmp_path)
    observations = _synthetic_windows_acls(monkeypatch, root, owner_overrides={root: "S-1-5-18"})
    observations[str(root)] = (0x1000, (("owner", 0x1F01FF, 0), ("S-1-1-0", mask, 0)))
    assert profile_module._read_windows_acl(root) is None


@pytest.mark.parametrize("mask", [0x20, 0x100000, 0x100020])
@pytest.mark.parametrize("owner_sid", ["owner", "S-1-5-18"])
def test_capability_traversal_is_separate_home_only_evidence(
    monkeypatch, tmp_path, mask, owner_sid
):
    root = _profile(tmp_path)
    observations = _synthetic_windows_acls(monkeypatch, root, owner_overrides={root: owner_sid})
    capability = "S-1-15-3-65536-101-202-303-404-505-606-707-808"
    observations[str(root)] = (0x1000, (("owner", 0x1F01FF, 0), (capability, mask, 0x10)))
    evidence = profile_module._read_windows_acl(root)
    assert evidence is not None
    assert evidence.home_traversal_grants == ((capability, mask, 0x10),)
    assert not profile_module._windows_acl_verifier(root)


@pytest.mark.parametrize("mask", [0, 1, 2, 4, 0x40, 0x10000, 0x20000, 0x40000, 0x80000, 0x1F01FF])
def test_capability_read_write_and_security_rights_are_rejected(monkeypatch, tmp_path, mask):
    root = _profile(tmp_path)
    observations = _synthetic_windows_acls(monkeypatch, root, owner_overrides={root: "S-1-5-18"})
    observations[str(root)] = (
        0x1000,
        (("owner", 0x1F01FF, 0), ("S-1-15-3-65536-101-202", mask, 0)),
    )
    assert profile_module._read_windows_acl(root) is None


@pytest.mark.parametrize(
    "trustee,flags,ace_type",
    [
        ("S-1-1-0", 0, 0),
        ("S-1-15-3-999-101", 0, 0),
        ("S-1-15-3-65536-101", 0x80, 0),
        ("S-1-15-3-65536-101", 0, 1),
        ("S-1-15-3-65536-101", 0, 5),
    ],
)
def test_home_traversal_requires_capability_allow_ace(
    monkeypatch, tmp_path, trustee, flags, ace_type
):
    root = _profile(tmp_path)
    config = root / ".smartbiaic" / "config.json"
    _synthetic_windows_acls(
        monkeypatch,
        root,
        file_aces=(("owner", 0x1F01FF, 0), (trustee, 0x100020, flags)),
        file_ace_type=ace_type,
    )
    assert profile_module._read_windows_acl(config) is None


def test_config_safely_inherits_verified_protected_parent_without_content_access(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _profile(tmp_path)
    _synthetic_windows_acls(monkeypatch, root)
    config = root / ".smartbiaic" / "config.json"
    original_open = Path.open

    def guarded_open(path: Path, *args: object, **kwargs: object):
        if path == config:
            raise AssertionError("profile config content accessed")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    binding = ExistingCliProfileBinding(
        root, "service", SmartBiProfileMode.MANAGED_SERVICE, "cli-existing-encrypted-profile-v1"
    )
    with binding.hold() as held:
        assert held == root
        binding.assert_identity()


@pytest.mark.parametrize(
    "evidence",
    [
        {"file_aces": (("owner", 0x1F01FF, 0x10), ("S-1-1-0", 0x120089, 0))},
        {"file_aces": (("S-1-1-0", 0x120089, 0x10),)},
        {"file_aces": (("owner", 0x1F01FF, 0),)},
        {"parent_control": 0x400},
        {"parent_flags": 0x2},
        {"parent_flags": 0x23},
        {"parent_flags": 0x43},
        {"file_aces": (("S-1-5-18", 0x1F01FF, 0x10),)},
        {"file_aces": (("owner", 0x1F01FF, 0x18),)},
        {"file_aces": (("owner", 0x120089, 0x10),)},
        {"file_aces": ()},
        {"file_owner": False},
        {"file_ace_type": 1},
        {"file_ace_type": 5},
        {"file_control": 0x1000, "file_aces": (("S-1-1-0", 0x120089, 0),)},
        {"unavailable": True},
    ],
    ids=[
        "broad-explicit-grant",
        "broad-inherited-grant",
        "missing-inheritance",
        "unprotected-parent",
        "parent-does-not-inherit-to-files",
        "parent-reserved-flag",
        "parent-audit-flag",
        "inherited-trustee-not-from-parent",
        "inherit-only-file-grant",
        "inherited-rights-disagree-with-parent",
        "empty-dacl",
        "untrusted-owner",
        "deny-ace",
        "unknown-ace-type",
        "protected-file-broad-grant",
        "unverifiable-file",
    ],
)
def test_unsafe_config_acl_evidence_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, evidence: dict
) -> None:
    root = _profile(tmp_path)
    _synthetic_windows_acls(monkeypatch, root, **evidence)
    binding = ExistingCliProfileBinding(
        root, "service", SmartBiProfileMode.MANAGED_SERVICE, "cli-existing-encrypted-profile-v1"
    )
    with pytest.raises(ValueError) as error:
        with binding.hold():
            pass
    assert str(error.value) == "profile identity untrusted"
    assert str(root) not in repr(error.value)


@pytest.mark.parametrize(
    ("parent_grants", "file_grants", "file_control"),
    [
        ((("owner", 0x1F01FF, 0x3),), (("owner", 0x1F01FF, 0),), 0x1000),
        (
            (("owner", 0x1F01FF, 0x3), ("S-1-5-18", 0x1F01FF, 0x3)),
            (("S-1-5-18", 0x1F01FF, 0x10), ("owner", 0x1F01FF, 0x10)),
            0x400,
        ),
        (
            (("owner", 0x1F01FF, 0x3),),
            (("owner", 0x1F01FF, 0x10), ("S-1-5-32-544", 0x120089, 0)),
            0x400,
        ),
        *[
            (
                (("owner", 0x1F01FF, 0), ("owner", generic, 0x9)),
                (("owner", specific, 0x10), ("owner", 0x120089, 0)),
                0x400,
            )
            for generic, specific in (
                (0x80000000, 0x120089),
                (0x40000000, 0x120116),
                (0x20000000, 0x1200A0),
                (0x10000000, 0x1F01FF),
            )
        ],
    ],
    ids=[
        "protected-file",
        "system-inheritance",
        "restricted-explicit",
        "read",
        "write",
        "execute",
        "all",
    ],
)
def test_restricted_config_acl_variants_are_accepted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    parent_grants: tuple,
    file_grants: tuple,
    file_control: int,
) -> None:
    root = _profile(tmp_path)
    _synthetic_windows_acls(
        monkeypatch,
        root,
        parent_aces=parent_grants,
        file_aces=file_grants,
        file_control=file_control,
    )
    binding = ExistingCliProfileBinding(
        root, "service", SmartBiProfileMode.MANAGED_SERVICE, "cli-existing-encrypted-profile-v1"
    )
    with binding.hold() as held:
        assert held == root


@pytest.mark.parametrize("parent_flags", [0x1, 0x3, 0x5, 0x7])
def test_supported_effective_parent_inheritance_flags_are_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, parent_flags: int
) -> None:
    root = _profile(tmp_path)
    _synthetic_windows_acls(monkeypatch, root, parent_flags=parent_flags)
    binding = ExistingCliProfileBinding(
        root, "service", SmartBiProfileMode.MANAGED_SERVICE, "cli-existing-encrypted-profile-v1"
    )
    with binding.hold() as held:
        assert held == root


@pytest.mark.parametrize("parent_flags", [0x9, 0xB, 0xD, 0xF])
def test_supported_inherit_only_parent_flags_are_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, parent_flags: int
) -> None:
    root = _profile(tmp_path)
    _synthetic_windows_acls(
        monkeypatch,
        root,
        parent_aces=(("owner", 0x120089, 0), ("owner", 0x1F01FF, parent_flags)),
        file_aces=(("owner", 0x120089, 0), ("owner", 0x1F01FF, 0x10)),
    )
    binding = ExistingCliProfileBinding(
        root, "service", SmartBiProfileMode.MANAGED_SERVICE, "cli-existing-encrypted-profile-v1"
    )
    with binding.hold() as held:
        assert held == root


@pytest.mark.parametrize("non_file_flags", [0x0, 0x2, 0x6, 0xA, 0xE])
def test_supported_non_file_parent_flags_do_not_create_child_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, non_file_flags: int
) -> None:
    root = _profile(tmp_path)
    _synthetic_windows_acls(
        monkeypatch,
        root,
        parent_aces=(
            ("S-1-5-18", 0x1F01FF, non_file_flags),
            ("owner", 0x1F01FF, 0x3),
        ),
        file_aces=(("owner", 0x1F01FF, 0x10),),
    )
    binding = ExistingCliProfileBinding(
        root, "service", SmartBiProfileMode.MANAGED_SERVICE, "cli-existing-encrypted-profile-v1"
    )
    with binding.hold() as held:
        assert held == root


def test_duplicate_inherited_aces_remain_exact_and_order_insensitive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _profile(tmp_path)
    _synthetic_windows_acls(
        monkeypatch,
        root,
        parent_aces=(
            ("owner", 0x1F01FF, 0x3),
            ("S-1-5-18", 0x120089, 0x5),
            ("owner", 0x1F01FF, 0x3),
        ),
        file_aces=(
            ("owner", 0x1F01FF, 0x10),
            ("owner", 0x1F01FF, 0x10),
            ("S-1-5-18", 0x120089, 0x10),
        ),
    )
    binding = ExistingCliProfileBinding(
        root, "service", SmartBiProfileMode.MANAGED_SERVICE, "cli-existing-encrypted-profile-v1"
    )
    with binding.hold() as held:
        assert held == root


def test_config_acl_drift_while_held_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _profile(tmp_path)
    observations = _synthetic_windows_acls(monkeypatch, root)
    binding = ExistingCliProfileBinding(
        root, "service", SmartBiProfileMode.MANAGED_SERVICE, "cli-existing-encrypted-profile-v1"
    )
    with pytest.raises(ValueError) as error:
        with binding.hold():
            observations[str(root / ".smartbiaic" / "config.json")] = (
                0x400,
                (("owner", 0x1F01FF, 0x10), ("S-1-1-0", 0x120089, 0)),
            )
            binding.assert_identity()
    assert str(error.value) == "profile identity untrusted"


@pytest.mark.parametrize("while_held", [False, True])
def test_config_acl_verifier_exception_is_redacted(tmp_path: Path, while_held: bool) -> None:
    root = _profile(tmp_path)
    fail = not while_held

    def verify_config(path: Path, parent: Path) -> bool:
        assert path == root / ".smartbiaic" / "config.json"
        assert parent == root / ".smartbiaic"
        if fail:
            raise RuntimeError("sensitive file verifier diagnostic")
        return True

    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
        config_acl_verifier=verify_config,
    )
    with pytest.raises(ValueError) as error:
        with binding.hold():
            fail = True
            binding.assert_identity()
    assert str(error.value) == "profile identity untrusted"
    assert "sensitive" not in repr(error.value)


def _profile(tmp_path: Path, *, provisioned: bool = True) -> Path:
    root = tmp_path / "dedicated"
    (root / ".smartbiaic").mkdir(parents=True)
    if provisioned:
        (root / ".smartbiaic" / "config.json").write_bytes(b"synthetic opaque profile evidence")
    return root


@pytest.mark.parametrize("provisioning", ["missing", "empty"])
def test_unprovisioned_profile_is_rejected(tmp_path: Path, provisioning: str) -> None:
    root = _profile(tmp_path, provisioned=False)
    if provisioning == "empty":
        (root / ".smartbiaic" / "config.json").touch()
    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    with pytest.raises(ValueError, match="profile"):
        with binding.hold():
            pass


def test_linked_profile_config_is_rejected_without_opening_it(tmp_path: Path) -> None:
    root = _profile(tmp_path, provisioned=False)
    target = tmp_path / "opaque-test-data"
    target.write_bytes(b"synthetic encrypted profile")
    try:
        (root / ".smartbiaic" / "config.json").symlink_to(target)
    except OSError:
        pytest.skip("symlink creation unavailable")
    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    with pytest.raises(ValueError, match="profile"):
        with binding.hold():
            pass


def test_existing_profile_is_held_without_touching_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = _profile(tmp_path)
    config = root / ".smartbiaic" / "config.json"
    binding = ExistingCliProfileBinding(
        root,
        "service-key_01",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    original_open = Path.open

    def guarded_open(path: Path, *args: object, **kwargs: object):
        if path == config:
            raise AssertionError("profile config was opened")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", guarded_open)
        with binding.hold() as held:
            assert held == root
            binding.assert_identity()
    assert config.read_bytes() == b"synthetic opaque profile evidence"


def test_missing_profile_root_does_not_fall_back_to_home(tmp_path: Path) -> None:
    binding = ExistingCliProfileBinding(
        tmp_path / "missing",
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    with pytest.raises(ValueError, match="profile"):
        with binding.hold():
            pass


def test_linked_profile_directory_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "dedicated"
    target = tmp_path / "target"
    target.mkdir()
    root.mkdir()
    try:
        (root / ".smartbiaic").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    with pytest.raises(ValueError, match="profile"):
        with binding.hold():
            pass


def test_unreadable_acl_evidence_fails_closed(tmp_path: Path) -> None:
    root = _profile(tmp_path)
    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: False,
    )
    with pytest.raises(ValueError, match="profile"):
        with binding.hold():
            pass


def test_acl_verifier_exception_is_redacted(tmp_path: Path) -> None:
    root = _profile(tmp_path)

    def fail_acl(_path: Path) -> bool:
        raise RuntimeError("sensitive verifier diagnostic")

    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=fail_acl,
    )
    with pytest.raises(ValueError, match="profile") as error:
        with binding.hold():
            pass
    assert "sensitive" not in str(error.value)


def test_acl_verifier_exception_while_held_is_redacted(tmp_path: Path) -> None:
    root = _profile(tmp_path)
    fail = False

    def verify_acl(_path: Path) -> bool:
        if fail:
            raise RuntimeError("sensitive verifier diagnostic")
        return True

    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=verify_acl,
    )
    with binding.hold():
        fail = True
        with pytest.raises(ValueError, match="profile") as error:
            binding.assert_identity()
        assert "sensitive" not in str(error.value)
        fail = False


def test_failed_initial_identity_check_releases_lease_for_retry(tmp_path: Path) -> None:
    root = _profile(tmp_path)
    checks = 0

    def verify_acl(_path: Path) -> bool:
        nonlocal checks
        checks += 1
        return checks != 4

    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=verify_acl,
    )
    with pytest.raises(ValueError, match="profile"):
        with binding.hold():
            pass
    with binding.hold() as held:
        assert held == root
        binding.assert_identity()


def test_profile_mutation_during_hold_is_detected(tmp_path: Path) -> None:
    root = _profile(tmp_path)
    binding = ExistingCliProfileBinding(
        root,
        "service",
        SmartBiProfileMode.MANAGED_SERVICE,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )
    with pytest.raises(ValueError, match="profile"):
        with binding.hold():
            (root / ".smartbiaic").rename(root / "moved")
            binding.assert_identity()


def test_account_key_validation_does_not_leak_value(tmp_path: Path) -> None:
    root = _profile(tmp_path)
    # Invent a fresh value; the newline is the invalid account-key input.
    SYNTHETIC_CREDENTIAL = secrets.token_hex(16)
    secret = "\n".join(("key", SYNTHETIC_CREDENTIAL))
    with pytest.raises(ValueError) as error:
        ExistingCliProfileBinding(
            root,
            secret,
            SmartBiProfileMode.MANAGED_SERVICE,
            "cli-existing-encrypted-profile-v1",
            acl_verifier=lambda _: True,
        )
    assert str(error.value) == "profile account key invalid"
    rendered = "".join(traceback.format_exception(error.value))
    assert SYNTHETIC_CREDENTIAL not in str(error.value)
    assert SYNTHETIC_CREDENTIAL not in repr(error.value)
    assert SYNTHETIC_CREDENTIAL not in rendered
