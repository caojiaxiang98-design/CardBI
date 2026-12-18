"""Local metadata trust, held artifacts and bounded output; no credential reads.

Provisioning and dependency-aware retention deletion belong to deployment and
the ledger respectively. These functions never fix ACLs or create private roots.
"""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import TemporaryDirectory
from threading import RLock
from typing import BinaryIO

from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile, SmartBiProfileMode
from cardbi.connector.smartbi.credentials import _PosixLease, _WindowsLease
from cardbi.connector.smartbi.output import ReservedOutput, reserve_output
from cardbi.connector.smartbi.profile import (
    AclOwnership,
    _read_windows_acl,
    _has_owner_read,
    _is_home_traversal_grant,
)
from cardbi.connector.smartbi.runner import _open_executable_lease
from cardbi.local_validation.settings import LocalSettings
from cardbi.security.safe_path import is_windows_reparse_point, resolve_safe_package_path


class LocalStorageError(ValueError):
    def __init__(self, code: str = "LOCAL_STORAGE_UNSAFE") -> None:
        # Error strings are closed, even if a caller passes an untrusted code.
        super().__init__(
            code
            if code in {"LOCAL_STORAGE_UNSAFE", "LOCAL_STORAGE_LIMIT_EXCEEDED"}
            else "LOCAL_STORAGE_UNSAFE"
        )


@dataclass(frozen=True, slots=True, repr=False)
class LocalAclEvidence:
    """Object-bound attestation; owner_can_read describes the current user's read grant.

    SYSTEM ownership never implies owner_is_current. Capability traversal grants
    remain separate evidence requiring the personal HOME policy at every check.
    """

    object_identity: tuple[int, int]
    owner_is_current: bool
    owner_can_read: bool
    untrusted_writers: bool
    protected: bool
    acl_sha256: str
    ownership: AclOwnership = AclOwnership.CURRENT
    home_traversal_grants: tuple[tuple[str, int, int], ...] = field(default=(), repr=False)


class _OwnerPolicy(Enum):
    CURRENT = "current"
    PERSONAL_HOME = "personal-home"


AclReader = Callable[[Path], LocalAclEvidence | None]
FreeBytesReader = Callable[[Path], int]


def _sha(value: object) -> str:
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()


def _metadata(path: Path) -> tuple[int, ...]:
    value = path.lstat()
    if stat.S_ISLNK(value.st_mode) or is_windows_reparse_point(value):
        raise LocalStorageError()
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
        value.st_mode,
        value.st_nlink,
    )


def _no_links(path: Path) -> None:
    if not path.is_absolute():
        raise LocalStorageError()
    for current in (*reversed(path.parents), path):
        value = current.lstat()
        if stat.S_ISLNK(value.st_mode) or is_windows_reparse_point(value):
            raise LocalStorageError()


def read_local_acl(path: Path) -> LocalAclEvidence | None:
    """Native, read-only owner/DACL evidence. Unknown ACL forms fail closed.

    Windows reuses the audited owner/SYSTEM/Administrators allow-ACE reader.
    Personal mode accepts its safe inherited grants; managed mode additionally
    requires protection. Unknown trustees (even read-only ones) are conservative
    failures, except separately attested capability traversal for personal HOME.
    No AccessCheck guess or permission mutation is used.
    """
    try:
        before = _metadata(path)
        ownership = AclOwnership.CURRENT
        home_traversal: tuple[tuple[str, int, int], ...] = ()
        if os.name == "nt":
            evidence = _read_windows_acl(path)
            if evidence is None:
                return None
            protected = evidence.protected
            ownership = evidence.ownership
            home_traversal = evidence.home_traversal_grants
            owner_read = _has_owner_read(evidence)
            fingerprint = _sha((protected, evidence.grants, ownership, home_traversal))
        elif os.name == "posix":
            details = path.lstat()
            if details.st_uid != getattr(os, "geteuid")() or details.st_mode & 0o077:
                return None
            protected = True
            owner_read = bool(details.st_mode & stat.S_IRUSR)
            fingerprint = _sha((details.st_uid, details.st_gid, details.st_mode))
        else:
            return None
        if before != _metadata(path):
            return None
        return LocalAclEvidence(
            (before[0], before[1]),
            ownership is AclOwnership.CURRENT,
            owner_read,
            False,
            protected,
            fingerprint,
            ownership,
            home_traversal,
        )
    except Exception:
        return None


def _require_acl(
    path: Path,
    reader: AclReader,
    *,
    protected: bool = False,
    owner_policy: _OwnerPolicy = _OwnerPolicy.CURRENT,
) -> LocalAclEvidence:
    try:
        before = _metadata(path)
        evidence = reader(path)
        if (
            not isinstance(evidence, LocalAclEvidence)
            or not (
                (evidence.ownership is AclOwnership.CURRENT and evidence.owner_is_current is True)
                or (
                    owner_policy is _OwnerPolicy.PERSONAL_HOME
                    and evidence.ownership is AclOwnership.TRUSTED_SYSTEM
                    and evidence.owner_is_current is False
                )
            )
            or (
                bool(evidence.home_traversal_grants)
                and owner_policy is not _OwnerPolicy.PERSONAL_HOME
            )
            or not all(_is_home_traversal_grant(*grant) for grant in evidence.home_traversal_grants)
            or evidence.owner_can_read is not True
            or evidence.untrusted_writers is not False
            or type(evidence.protected) is not bool
            or (protected and not evidence.protected)
            or evidence.object_identity != (before[0], before[1])
            or not isinstance(evidence.acl_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", evidence.acl_sha256) is None
            or before != _metadata(path)
        ):
            raise LocalStorageError()
        return evidence
    except Exception:
        raise LocalStorageError() from None


def _profile_acl(path: Path, settings: LocalSettings, reader: AclReader) -> LocalAclEvidence:
    personal_home = (
        settings.profile_mode is SmartBiProfileMode.PERSONAL_NONFORMAL
        and path == settings.profile_root
    )
    return _require_acl(
        path,
        reader,
        protected=settings.profile_mode is SmartBiProfileMode.MANAGED_SERVICE,
        owner_policy=_OwnerPolicy.PERSONAL_HOME if personal_home else _OwnerPolicy.CURRENT,
    )


def _hold_directories(
    paths: tuple[Path, ...], stack: ExitStack
) -> tuple[_PosixLease | _WindowsLease, ...]:
    """Hold ancestors too, so a rename of an ancestor cannot substitute the path."""
    guards: list[_PosixLease | _WindowsLease] = []
    seen: set[Path] = set()
    lease_type = _WindowsLease if os.name == "nt" else _PosixLease
    for path in paths:
        _no_links(path)
        for current in (*reversed(path.parents), path):
            if current in seen:
                continue
            if not current.is_dir():
                raise LocalStorageError()
            seen.add(current)
            guard = lease_type(current, current)
            stack.callback(guard.close)
            guard.assert_identity()
            guards.append(guard)
    return tuple(guards)


@dataclass(frozen=True, slots=True, repr=False)
class _HeldArtifact:
    path: Path
    stream: BinaryIO
    metadata: tuple[int, ...]
    acl: LocalAclEvidence

    def assert_identity(self, reader: AclReader) -> None:
        _no_links(self.path)
        held = os.fstat(self.stream.fileno())
        if (
            _metadata(self.path) != self.metadata
            or (held.st_dev, held.st_ino, held.st_size, held.st_mtime_ns) != self.metadata[:4]
            or _require_acl(self.path, reader) != self.acl
        ):
            raise LocalStorageError()


def _hold_artifact(
    path: Path,
    digest: str,
    limit: int,
    reader: AclReader,
    stack: ExitStack,
    *,
    capability: bool = False,
) -> _HeldArtifact:
    _no_links(path)
    before = _metadata(path)
    if not stat.S_ISREG(before[5]) or not 0 < before[2] <= limit or before[6] != 1:
        raise LocalStorageError()
    acl = _require_acl(path, reader)
    stream = stack.enter_context(_open_executable_lease(path))
    result = _HeldArtifact(path, stream, before, acl)
    result.assert_identity(reader)
    hashed = hashlib.sha256()
    remaining = limit + 1
    data = bytearray()
    while remaining and (chunk := stream.read(min(65536, remaining))):
        remaining -= len(chunk)
        hashed.update(chunk)
        if capability:
            data.extend(chunk)
    if remaining == 0 or stream.tell() != before[2] or hashed.hexdigest() != digest:
        raise LocalStorageError()
    if capability:
        SmartBiCliCapabilityProfile.from_json_bytes(bytes(data))
    stream.seek(0)
    result.assert_identity(reader)
    return result


@dataclass(slots=True, repr=False)
class LocalProfileLease:
    """Metadata-only profile identity plus held approved executable/capability.

    Paths/handles are internal. The generation is safe opaque plan/reuse evidence,
    not proof of login or of the remote account's contents.
    """

    binding_generation: str
    _settings: LocalSettings = field(repr=False)
    _reader: AclReader = field(repr=False)
    _guards: tuple[_PosixLease | _WindowsLease, ...] = field(repr=False)
    _facts: tuple[tuple[Path, tuple[int, ...], LocalAclEvidence], ...] = field(repr=False)
    _artifacts: tuple[_HeldArtifact, ...] = field(repr=False)
    _active: bool = field(default=True, repr=False)

    @property
    def account_key(self) -> str:
        return self._settings.policy.account_key

    @property
    def profile_root(self) -> Path:
        return self._settings.profile_root

    def assert_identity(self) -> None:
        try:
            if not self._active:
                raise LocalStorageError()
            for guard in self._guards:
                guard.assert_identity()
            for path, metadata, acl in self._facts:
                _no_links(path)
                if (
                    _metadata(path) != metadata
                    or _profile_acl(path, self._settings, self._reader) != acl
                ):
                    raise LocalStorageError()
            for artifact in self._artifacts:
                artifact.assert_identity(self._reader)
        except LocalStorageError:
            raise
        except OSError, ValueError:
            raise LocalStorageError() from None


@contextmanager
def hold_local_profile(
    settings: LocalSettings, *, acl_reader: AclReader | None = None
) -> Iterator[LocalProfileLease]:
    """Never opens config.json, including on Windows (directory handles only)."""
    reader = read_local_acl if acl_reader is None else acl_reader
    try:
        settings.__post_init__()
        with ExitStack() as stack:
            home = settings.profile_root
            profile = home / ".smartbiaic"
            config = profile / "config.json"
            guards = _hold_directories(
                (profile, settings.executable.parent, settings.capability_profile_path.parent),
                stack,
            )
            _no_links(config)
            config_details = _metadata(config)
            if (
                not stat.S_ISREG(config_details[5])
                or config_details[2] <= 0
                or config_details[6] != 1
            ):
                raise LocalStorageError()
            facts = tuple(
                (path, _metadata(path), _profile_acl(path, settings, reader))
                for path in (home, profile, config)
            )
            artifacts = (
                _hold_artifact(
                    settings.executable,
                    settings.executable_sha256,
                    settings.policy.max_source_bytes,
                    reader,
                    stack,
                ),
                _hold_artifact(
                    settings.capability_profile_path,
                    settings.capability_profile_sha256,
                    4096,
                    reader,
                    stack,
                    capability=True,
                ),
            )
            generation = _sha(
                (
                    settings.binding_generation,
                    settings.policy.account_key,
                    settings.profile_mode.value,
                    tuple(
                        (str(p), m, a.acl_sha256, a.ownership, a.home_traversal_grants)
                        for p, m, a in facts
                    ),
                    tuple((str(a.path), a.metadata, a.acl.acl_sha256) for a in artifacts),
                    settings.executable_sha256,
                    settings.capability_profile_sha256,
                )
            )
            lease = LocalProfileLease(generation, settings, reader, guards, facts, artifacts)
            try:
                lease.assert_identity()
                yield lease
                lease.assert_identity()
            finally:
                lease._active = False
    except LocalStorageError:
        raise
    except OSError, ValueError:
        raise LocalStorageError() from None


@dataclass(frozen=True, slots=True)
class LocalPreflight:
    local_ready: bool
    binding_generation: str
    artifact_sha256: str
    capability_sha256: str
    used_storage_bytes: int
    available_bytes: int
    source_ready: bool = field(default=False, init=False)
    login_verified: bool = field(default=False, init=False)


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def _storage_usage(settings: LocalSettings, reader: AclReader) -> int:
    """Metadata only, bounded traversal, including backups and unknown owned files.

    Every pending output reserves a full source allowance until it is moved by
    the caller into evidence. No retention deletion or budget reset occurs here.
    """
    total = 0
    count = 0
    pending = [settings.storage_root]
    seen: set[tuple[int, int]] = set()
    with ExitStack() as stack:
        while pending:
            directory = pending.pop()
            guards = _hold_directories((directory,), stack)
            _require_acl(directory, reader)
            with os.scandir(directory) as entries:
                for entry in entries:
                    count += 1
                    if count > 100000:
                        raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")
                    path = Path(entry.path)
                    details = _metadata(path)
                    if (details[0], details[1]) in seen:
                        raise LocalStorageError()
                    seen.add((details[0], details[1]))
                    _require_acl(path, reader)
                    if stat.S_ISDIR(details[5]):
                        pending.append(path)
                    elif stat.S_ISREG(details[5]) and details[6] == 1:
                        total += (
                            max(details[2], settings.policy.max_source_bytes)
                            if (path.parent == settings.temp_root and path.suffix == ".csv")
                            else details[2]
                        )
                    else:
                        raise LocalStorageError()
                    if total > settings.policy.max_storage_bytes:
                        raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")
            for guard in guards:
                guard.assert_identity()
    return total


def _capacity(
    settings: LocalSettings, reader: AclReader, free: FreeBytesReader, *, reserve: int = 0
) -> tuple[int, int]:
    used = _storage_usage(settings, reader)
    try:
        samples = tuple(free(path) for path in settings.storage_roots)
        if any(type(sample) is not int or sample < 0 for sample in samples):
            raise LocalStorageError()
        available = min(samples)
    except Exception:
        raise LocalStorageError() from None
    if (
        type(available) is not int
        or available < settings.policy.max_source_bytes
        or used + reserve > settings.policy.max_storage_bytes
    ):
        raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")
    return used, available


def _storage_boundary(
    settings: LocalSettings, reader: AclReader, stack: ExitStack
) -> tuple[_PosixLease | _WindowsLease, ...]:
    guards = _hold_directories(settings.storage_roots, stack)
    for root in (settings.storage_root, *settings.storage_roots):
        _require_acl(root, reader)
    return guards


def preflight_local(
    settings: LocalSettings,
    *,
    acl_reader: AclReader | None = None,
    free_bytes: FreeBytesReader | None = None,
) -> LocalPreflight:
    reader = read_local_acl if acl_reader is None else acl_reader
    free = _free_bytes if free_bytes is None else free_bytes
    try:
        with hold_local_profile(settings, acl_reader=reader) as profile, ExitStack() as stack:
            guards = _storage_boundary(settings, reader, stack)
            used, available = _capacity(
                settings, reader, free, reserve=settings.policy.max_source_bytes
            )
            for guard in guards:
                guard.assert_identity()
            profile.assert_identity()
            return LocalPreflight(
                True,
                profile.binding_generation,
                settings.executable_sha256,
                settings.capability_profile_sha256,
                used,
                available,
            )
    except LocalStorageError:
        raise
    except OSError, ValueError:
        raise LocalStorageError() from None


@dataclass(slots=True, repr=False)
class LocalOutputLease:
    """Borrowed original object; pass descriptor to parsers, never reopen by path."""

    _reserved: ReservedOutput
    _settings: LocalSettings
    _reader: AclReader
    _free: FreeBytesReader
    _guards: tuple[_PosixLease | _WindowsLease, ...]
    _active: bool = True

    @property
    def path(self) -> Path:
        return self._reserved.path

    @property
    def reserved_output(self) -> ReservedOutput:
        """Borrow only while this lease is active; keep the lease around parsing."""
        if not self._active:
            raise LocalStorageError()
        return self._reserved

    @property
    def descriptor(self) -> int:
        if not self._active:
            raise LocalStorageError()
        return self._reserved.descriptor

    def assert_identity(self) -> None:
        try:
            if not self._active:
                raise LocalStorageError()
            for guard in self._guards:
                guard.assert_identity()
            self._reserved.assert_identity()
            _require_acl(self.path, self._reader)
            if os.fstat(self.descriptor).st_size > self._settings.policy.max_source_bytes:
                raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")
            _capacity(self._settings, self._reader, self._free)
        except LocalStorageError:
            raise
        except OSError, ValueError:
            raise LocalStorageError() from None


def _attempt_key(value: str) -> str:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value) is None
        or value.upper()
        in {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            *(f"COM{i}" for i in range(10)),
            *(f"LPT{i}" for i in range(10)),
        }
    ):
        raise LocalStorageError()
    return value + ".csv"


@dataclass(slots=True, repr=False)
class LocalCapacityReservation:
    """Held headroom for the serialized worker's pending CSV and retained writes.

    A pending temp CSV already counts one full allowance in _storage_usage.
    bind_output transfers that allowance to the observed file; before_write
    transfers remaining headroom to bytes the caller is about to retain.
    This is not a substitute for the coordinator's single-worker fencing.
    """

    _settings: LocalSettings
    _reader: AclReader
    _free: FreeBytesReader
    _guards: tuple[_PosixLease | _WindowsLease, ...]
    _remaining: int
    _active: bool = True
    _output_bound: bool = False

    def assert_capacity(self) -> None:
        if not self._active:
            raise LocalStorageError()
        for guard in self._guards:
            guard.assert_identity()
        _, available = _capacity(self._settings, self._reader, self._free, reserve=self._remaining)
        if available < self._remaining:
            raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")

    def bind_output(self, output: LocalOutputLease) -> None:
        if (
            not self._active
            or self._output_bound
            or output._settings != self._settings
            or self._remaining < self._settings.policy.max_source_bytes
        ):
            raise LocalStorageError()
        output.assert_identity()
        # The newly materialized temp object is now charged by _storage_usage,
        # including its full future source allowance, rather than this token.
        self._remaining -= self._settings.policy.max_source_bytes
        self._output_bound = True
        self.assert_capacity()

    def before_write(self, size: int) -> None:
        if not self._output_bound or type(size) is not int or not 0 <= size <= self._remaining:
            raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")
        self.assert_capacity()
        # Charge BEFORE the write. Even a partial failed write stays within this
        # allowance; no evidence deletion/refund/retry follows a failed archive.
        self._remaining -= size


@contextmanager
def reserve_local_capacity(
    settings: LocalSettings,
    *,
    reserve_bytes: int,
    acl_reader: AclReader | None = None,
    free_bytes: FreeBytesReader | None = None,
) -> Iterator[LocalCapacityReservation]:
    """Opt-in retained-copy reservation; existing output admission is unchanged."""
    reader = read_local_acl if acl_reader is None else acl_reader
    free = _free_bytes if free_bytes is None else free_bytes
    try:
        if type(reserve_bytes) is not int or reserve_bytes < settings.policy.max_source_bytes:
            raise LocalStorageError()
        settings.__post_init__()
        with ExitStack() as stack:
            guards = _storage_boundary(settings, reader, stack)
            reservation = LocalCapacityReservation(settings, reader, free, guards, reserve_bytes)
            try:
                reservation.assert_capacity()
                yield reservation
                reservation.assert_capacity()
            finally:
                reservation._active = False
    except LocalStorageError:
        raise
    except OSError, ValueError:
        raise LocalStorageError() from None


@contextmanager
def reserve_local_retained_capacity(
    settings: LocalSettings,
    *,
    reserve_bytes: int,
    acl_reader: AclReader | None = None,
    free_bytes: FreeBytesReader | None = None,
) -> Iterator[LocalCapacityReservation]:
    """Held report-write headroom with no pending native output to bind.

    Source execution must still use reserve_local_capacity/bind_output. This
    separate entry only admits retained writes by the serialized worker; it
    cannot reserve or launch a source process, and never refunds charged bytes.
    """
    reader = read_local_acl if acl_reader is None else acl_reader
    free = _free_bytes if free_bytes is None else free_bytes
    if type(reserve_bytes) is not int or not 0 <= reserve_bytes <= settings.policy.max_source_bytes:
        raise LocalStorageError()
    settings.__post_init__()
    with ExitStack() as stack:
        guards = _storage_boundary(settings, reader, stack)
        reservation = LocalCapacityReservation(settings, reader, free, guards, reserve_bytes,
                                               _output_bound=True)
        try:
            reservation.assert_capacity()
            yield reservation
            reservation.assert_capacity()
        finally:
            reservation._active = False


# In-process bookkeeping for overlapping held inputs. The existing serialized
# Worker/fencing is still required across processes; this is not an OS quota.
_scratch_lock = RLock()
_scratch_live: dict[Path, list["LocalScratchCapacity"]] = {}
_SCRATCH_CREDIT_BYTES = 64 * 1024


def _scratch_visible(
    root: Path,
    reader: AclReader,
    *,
    excluded: frozenset[Path] = frozenset(),
    settings: LocalSettings | None = None,
) -> int:
    total, count = 0, 0
    pending = [root]
    seen: set[tuple[int, int]] = set()
    with ExitStack() as stack:
        while pending:
            directory = pending.pop()
            guards = _hold_directories((directory,), stack)
            _require_acl(directory, reader)
            with os.scandir(directory) as entries:
                for entry in entries:
                    count += 1
                    if count > 100000:
                        raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")
                    path = Path(entry.path)
                    facts = _metadata(path)
                    identity = (facts[0], facts[1])
                    if identity in seen:
                        raise LocalStorageError()
                    seen.add(identity)
                    _require_acl(path, reader)
                    if stat.S_ISDIR(facts[5]):
                        if path not in excluded:
                            pending.append(path)
                    elif stat.S_ISREG(facts[5]) and facts[6] == 1:
                        total += (
                            max(facts[2], settings.policy.max_source_bytes)
                            if settings is not None
                            and path.parent == settings.temp_root
                            and path.suffix == ".csv"
                            else facts[2]
                        )
                    else:
                        raise LocalStorageError()
            for guard in guards:
                guard.assert_identity()
    return total


def _scratch_external_usage(
    settings: LocalSettings, reader: AclReader, excluded: frozenset[Path]
) -> int:
    # Exclude registered children in the traversal itself, never by subtracting
    # a later visible-byte sample from an earlier whole-root sample. Buffered
    # writes may become visible between those samples.
    return _scratch_visible(settings.storage_root, reader, excluded=excluded, settings=settings)


@dataclass(slots=True, repr=False)
class LocalScratchCapacity:
    """Cumulative admitted bytes for one unique workspace until actual cleanup.

    Charges include bounded unused credit, failed writes, buffers, and unlinked
    held objects. They are never refunded by observing smaller named file sizes.
    Root scans replace ONLY registered workspaces' visible bytes with their own
    charges. Another workspace can never supply this guard with flushed credit.
    """

    _settings: LocalSettings
    _reader: AclReader
    _free: FreeBytesReader
    _guards: tuple[_PosixLease | _WindowsLease, ...]
    _work_root: Path
    _identity: tuple[int, int]
    _charged: int = 0
    _credit: int = 0
    _active: bool = True

    @property
    def work_root(self) -> Path:
        return self._work_root

    def _measure(self) -> tuple[int, int]:
        if not self._active:
            raise LocalStorageError()
        for guard in self._guards:
            guard.assert_identity()
        for root in (self._settings.storage_root, *self._settings.storage_roots):
            _require_acl(root, self._reader)
        owners = _scratch_live.get(self._settings.storage_root, [])
        for owner in owners:
            if _metadata(owner.work_root)[:2] != owner._identity:
                raise LocalStorageError()
        used = _scratch_external_usage(
            self._settings, self._reader, frozenset(owner.work_root for owner in owners)
        )
        outstanding = 0
        for owner in owners:
            if _metadata(owner.work_root)[:2] != owner._identity:
                raise LocalStorageError()
            visible = _scratch_visible(owner.work_root, owner._reader)
            if visible > owner._charged:
                raise LocalStorageError()
            # Do not count named bytes twice. Cumulative charges cover even the
            # bytes which remain buffered, unlinked, or partially written.
            used += owner._charged
            outstanding += owner._charged - visible
        samples = tuple(self._free(root) for root in self._settings.storage_roots)
        if any(type(value) is not int or value < 0 for value in samples):
            raise LocalStorageError()
        physical = min(samples) - outstanding - self._settings.policy.max_source_bytes
        aggregate = self._settings.policy.max_storage_bytes - used
        if min(physical, aggregate) < 0:
            raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")
        return aggregate, physical

    def assert_capacity(self) -> None:
        try:
            with _scratch_lock:
                self._measure()
        except LocalStorageError:
            raise
        except Exception:
            raise LocalStorageError() from None

    def before_write(self, size: int) -> None:
        try:
            if not self._active or type(size) is not int or size < 0:
                raise LocalStorageError()
            with _scratch_lock:
                needed = max(0, size - self._credit)
                if needed:
                    aggregate, physical = self._measure()
                    headroom = min(aggregate, physical)
                    if headroom < needed:
                        raise LocalStorageError("LOCAL_STORAGE_LIMIT_EXCEEDED")
                    grant = min(headroom, max(needed, _SCRATCH_CREDIT_BYTES))
                    self._charged += grant
                    self._credit += grant
                self._credit -= size
        except LocalStorageError:
            raise
        except Exception:
            raise LocalStorageError() from None


@contextmanager
def hold_local_scratch_capacity(
    settings: LocalSettings,
    *,
    acl_reader: AclReader | None = None,
    free_bytes: FreeBytesReader | None = None,
) -> Iterator[LocalScratchCapacity]:
    """Hold a fresh private scratch child, never provision roots or touch RAW.

    Use only work_root for charged writes. Consumers must close all snapshots
    before exit. Failed cleanup retains its registration/charges, failing closed.
    """
    reader = read_local_acl if acl_reader is None else acl_reader
    free = _free_bytes if free_bytes is None else free_bytes
    consumer_error: BaseException | None = None
    try:
        settings.__post_init__()
        with ExitStack() as roots:
            guards = _storage_boundary(settings, reader, roots)
            directory = TemporaryDirectory(prefix="local-scratch-", dir=settings.temp_root)
            work = Path(directory.name)
            facts = _metadata(work)
            capacity = LocalScratchCapacity(
                settings, reader, free, guards, work, (facts[0], facts[1])
            )
            with _scratch_lock:
                _scratch_live.setdefault(settings.storage_root, []).append(capacity)
            try:
                with ExitStack() as workspace:
                    capacity._guards += _hold_directories((work,), workspace)
                    capacity.assert_capacity()
                    try:
                        yield capacity
                    except BaseException as error:
                        consumer_error = error
                        raise
                    capacity.assert_capacity()
            finally:
                capacity._active = False
                try:
                    # The only deletion target is this generated child. Root
                    # directory identities remain held through its cleanup.
                    if (
                        _metadata(work)[:2] != capacity._identity
                        or work.parent != settings.temp_root
                    ):
                        raise LocalStorageError()
                    directory.cleanup()
                except Exception:
                    if consumer_error is None:
                        raise LocalStorageError() from None
                else:
                    with _scratch_lock:
                        _scratch_live[settings.storage_root].remove(capacity)
                        if not _scratch_live[settings.storage_root]:
                            del _scratch_live[settings.storage_root]
    except LocalStorageError:
        raise
    except Exception:
        if consumer_error is not None:
            raise
        raise LocalStorageError() from None


@contextmanager
def reserve_local_output(
    attempt_id: str,
    settings: LocalSettings,
    *,
    acl_reader: AclReader | None = None,
    free_bytes: FreeBytesReader | None = None,
) -> Iterator[LocalOutputLease]:
    reader = read_local_acl if acl_reader is None else acl_reader
    free = _free_bytes if free_bytes is None else free_bytes
    try:
        name = _attempt_key(attempt_id)
        settings.__post_init__()
        with ExitStack() as stack:
            guards = _storage_boundary(settings, reader, stack)
            _capacity(settings, reader, free, reserve=settings.policy.max_source_bytes)
            path = resolve_safe_package_path(settings.temp_root, name, "local output")
            reserved = stack.enter_context(reserve_output(path))
            lease = LocalOutputLease(reserved, settings, reader, free, guards)
            try:
                lease.assert_identity()
                yield lease
                lease.assert_identity()
            finally:
                lease._active = False
    except LocalStorageError:
        raise
    except OSError, ValueError:
        raise LocalStorageError() from None
