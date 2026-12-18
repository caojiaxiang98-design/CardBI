"""Non-mutating Task10 prechecks; no runtime imports, environment or source access."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import sys


ACTIONS = ("backup-check", "start-check", "stop-check")
MANUAL_GATES = (
    "EXACT_DEPLOYMENT_TARGET_APPROVAL",
    "DATABASE_INSTANCE_SCHEMA_GRANTS_AND_MIGRATIONS",
    "DIRECTORY_OWNER_EFFECTIVE_ACL_AND_CAPACITY",
    "FRESH_PROCESS_PORT_IDENTITY_AND_SOURCE_QUIESCENCE",
    "QUEUE_BUDGET_AND_UNKNOWN_EFFECT_REVIEW",
    "CONSISTENT_BACKUP_AND_ISOLATED_RESTORE",
    "SEPARATELY_AUTHORIZED_LIFECYCLE_EXECUTION",
)


@dataclass(frozen=True, slots=True, repr=False)
class ProcessIdentity:
    pid: int
    started_ns: int
    role: str
    owner_ref: str


@dataclass(frozen=True, slots=True, repr=False)
class ProcessDescriptor:
    identity: ProcessIdentity
    active_children: int
    tree_complete: bool


@dataclass(frozen=True, slots=True, repr=False)
class ProcessSnapshot:
    """Caller declarations for pure checks, never persisted or treated as native proof."""

    processes: tuple[ProcessDescriptor, ...]
    listener_pids: tuple[int, ...]
    complete: bool


@dataclass(frozen=True, slots=True, repr=False)
class Target:
    listen_host: str
    listen_port: int
    database_host: str
    database_port: int
    schema: str
    control_user: str
    read_user: str
    worker_user: str
    owner_ref: str
    storage_root: Path
    backup_root: Path
    allowed_roots: tuple[Path, ...]
    stop_target: ProcessIdentity | None = None


def _result(
    action: str, code: str, *, paths: str = "unverified", processes: str = "unverified"
) -> dict[str, object]:
    return {
        "action": action if action in ACTIONS else "unrecognized",
        "mode": "precheck_only",
        "status": "passed_declared_checks" if code == "CHECKS_PASSED" else "refused",
        "code": code,
        "execution_permitted": False,
        "path_checks": paths,
        "process_checks": processes,
        "pending_gates": MANUAL_GATES,
    }


def _valid_target(target: Target) -> bool:
    return (
        target.listen_host == "127.0.0.1"
        and type(target.listen_port) is int
        and target.listen_port == 8091
        and target.database_host in {"127.0.0.1", "::1"}
        and type(target.database_port) is int
        and 1 <= target.database_port <= 65535
        and re.fullmatch(r"cardbi_local_[a-z0-9_]{1,48}", target.schema) is not None
        and target.control_user == "cardbi_local_control"
        and target.read_user == "cardbi_local_read"
        and target.worker_user == "cardbi_local_worker"
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", target.owner_ref) is not None
    )


def _narrow_root(path: Path) -> bool:
    if not isinstance(path, Path) or not path.is_absolute() or path.drive.startswith("\\\\"):
        return False
    parts = path.parts[1:]
    if not 3 <= len(parts) <= 32 or len(str(path)) > 1024:
        return False
    if path.name.casefold() in {
        "users",
        "home",
        "projects",
        "cardbi",
        "desktop",
        "documents",
        "downloads",
        "temp",
        "tmp",
        "windows",
        "program files",
        "program files (x86)",
        "appdata",
    }:
        return False
    for part in parts:
        if (
            part == ".."
            or part.casefold() in {".smartbiaic", ".git", ".codex", ".agents", ".aws"}
            or part.casefold().startswith(".env")
            or re.search(r'[<>:"|?*\x00-\x1f]', part)
            or part.endswith((".", " "))
            or re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", part)
        ):
            return False
    return True


def _valid_roots(target: Target) -> bool:
    roots = target.allowed_roots
    if not isinstance(roots, tuple) or not 1 <= len(roots) <= 2:
        return False
    if len(set(roots)) != len(roots):
        return False
    if not all(_narrow_root(p) for p in (*roots, target.storage_root, target.backup_root)):
        return False
    if target.storage_root not in roots or target.backup_root == target.storage_root:
        return False
    if target.backup_root == target.storage_root / "backups":
        return True
    return (
        target.backup_root in roots
        and target.backup_root not in target.storage_root.parents
        and target.storage_root not in target.backup_root.parents
    )


def _directory_metadata(target: Target, inspect: Callable[[Path], os.stat_result]) -> bool:
    # Ancestors first; never resolve/follow links or enumerate/read directory contents.
    visited: set[Path] = set()
    try:
        for root in (*target.allowed_roots, target.storage_root, target.backup_root):
            for path in (*reversed(root.parents), root):
                if path in visited:
                    continue
                facts = inspect(path)
                if (
                    not stat.S_ISDIR(facts.st_mode)
                    or getattr(facts, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    return False
                visited.add(path)
        return True
    except Exception:
        return False


def _valid_identity(identity: ProcessIdentity) -> bool:
    return (
        type(identity) is ProcessIdentity
        and type(identity.pid) is int
        and 0 < identity.pid < 2**32
        and type(identity.started_ns) is int
        and identity.started_ns > 0
    )


def _process_code(action: str, target: Target, snapshot: ProcessSnapshot | None) -> str:
    if snapshot is None:
        return "PROCESS_EVIDENCE_REQUIRED"
    if (
        type(snapshot) is not ProcessSnapshot
        or snapshot.complete is not True
        or type(snapshot.processes) is not tuple
        or len(snapshot.processes) > 8
        or type(snapshot.listener_pids) is not tuple
        or len(snapshot.listener_pids) > 8
        or any(type(pid) is not int or not 0 < pid < 2**32 for pid in snapshot.listener_pids)
        or len(set(snapshot.listener_pids)) != len(snapshot.listener_pids)
    ):
        return "PROCESS_EVIDENCE_REFUSED"
    identities = {}
    for descriptor in snapshot.processes:
        if (
            type(descriptor) is not ProcessDescriptor
            or not _valid_identity(descriptor.identity)
            or type(descriptor.active_children) is not int
            or descriptor.active_children < 0
        ):
            return "PROCESS_EVIDENCE_REFUSED"
        identity = descriptor.identity
        if identity.pid in identities:
            return "PROCESS_EVIDENCE_REFUSED"
        if identity.role not in {"console", "worker"} or identity.owner_ref != target.owner_ref:
            return "PROCESS_IDENTITY_UNKNOWN"
        if descriptor.tree_complete is not True or descriptor.active_children:
            return "PROCESS_TREE_UNQUIESCENT"
        identities[identity.pid] = identity
    if any(
        pid not in identities or identities[pid].role != "console" for pid in snapshot.listener_pids
    ):
        return "PROCESS_IDENTITY_UNKNOWN"
    if action in {"backup-check", "start-check"}:
        return "DOMAIN_NOT_STOPPED" if identities else "CHECKS_PASSED"
    expected = target.stop_target
    if (
        expected is None
        or not _valid_identity(expected)
        or identities.get(expected.pid) != expected
    ):
        return "PROCESS_TARGET_REFUSED"
    return "CHECKS_PASSED"


def evaluate(
    action: str,
    target: Target,
    *,
    inspect: Callable[[Path], os.stat_result] = os.lstat,
    snapshot: ProcessSnapshot | None = None,
) -> dict[str, object]:
    """Check declarations and metadata only; never establish runtime authority."""
    if action not in ACTIONS:
        return _result(action, "ACTION_REFUSED")
    try:
        if not _valid_target(target) or (action != "stop-check" and target.stop_target is not None):
            return _result(action, "TARGET_REFUSED")
        if not _valid_roots(target):
            return _result(action, "ROOT_REFUSED")
        if not _directory_metadata(target, inspect):
            return _result(action, "PATH_METADATA_REFUSED", paths="refused")
        code = _process_code(action, target, snapshot)
        return _result(
            action,
            code,
            paths="passed",
            processes=(
                "unverified"
                if snapshot is None
                else ("passed" if code == "CHECKS_PASSED" else "refused")
            ),
        )
    except Exception:
        return _result(action, "CHECK_UNAVAILABLE")


def _arguments(argv: Sequence[str]) -> tuple[str, Target]:
    # Exact pairs only: no abbreviation, argument files, environment expansion or echo.
    required = {
        "listen-host",
        "listen-port",
        "database-host",
        "database-port",
        "schema",
        "control-user",
        "read-user",
        "worker-user",
        "owner-ref",
        "storage-root",
        "backup-root",
    }
    stop_fields = (
        {"process-role", "pid", "started-ns"} if argv and argv[0] == "stop-check" else set()
    )
    required |= stop_fields
    if not argv or argv[0] not in ACTIONS or not 1 <= len(argv) <= 33 or len(argv) % 2 != 1:
        raise ValueError
    values: dict[str, str] = {}
    roots = []
    for flag, value in zip(argv[1::2], argv[2::2], strict=True):
        if not isinstance(value, str) or not 1 <= len(value) <= 1024:
            raise ValueError
        if flag == "--allowed-root":
            roots.append(Path(value))
        elif flag.startswith("--") and flag[2:] in required and flag[2:] not in values:
            values[flag[2:]] = value
        else:
            raise ValueError
    if set(values) != required or not roots:
        raise ValueError
    stop_target = None
    if stop_fields:
        stop_target = ProcessIdentity(
            int(values["pid"]),
            int(values["started-ns"]),
            values["process-role"],
            values["owner-ref"],
        )
        if not _valid_identity(stop_target) or stop_target.role not in {"console", "worker"}:
            raise ValueError
    return argv[0], Target(
        listen_host=values["listen-host"],
        listen_port=int(values["listen-port"]),
        database_host=values["database-host"],
        database_port=int(values["database-port"]),
        schema=values["schema"],
        control_user=values["control-user"],
        read_user=values["read-user"],
        worker_user=values["worker-user"],
        owner_ref=values["owner-ref"],
        storage_root=Path(values["storage-root"]),
        backup_root=Path(values["backup-root"]),
        allowed_roots=tuple(roots),
        stop_target=stop_target,
    )


def main(argv: Sequence[str] | None = None) -> int:
    try:
        action, target = _arguments(sys.argv[1:] if argv is None else argv)
    except Exception:
        print(json.dumps(_result("", "ARGUMENTS_REFUSED")))
        return 2
    try:
        result = evaluate(action, target)
    except Exception:
        result = _result(action, "CHECK_UNAVAILABLE")
    print(json.dumps(result))
    return 0 if result["code"] == "CHECKS_PASSED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
