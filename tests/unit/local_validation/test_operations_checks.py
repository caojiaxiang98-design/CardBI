"""Operations prechecks use generated directories and declarations, never live services."""

from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import stat
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import URL


SCRIPT = Path(__file__).parents[3] / "ops/local-validation/operations_checks.py"
SYNTHETIC_CREDENTIAL = "secret"
SYNTHETIC_CREDENTIAL_2 = "secret-value"


@pytest.fixture(scope="module")
def checks():
    assert SCRIPT.is_file(), "Task10 operations safety entrypoint is missing"
    spec = importlib.util.spec_from_file_location("task10_operations_checks", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def target(checks, tmp_path):
    storage = tmp_path / "local-validation"
    storage.mkdir()
    backup = storage / "backups"
    backup.mkdir()
    return checks.Target(
        listen_host="127.0.0.1",
        listen_port=8091,
        database_host="127.0.0.1",
        database_port=13306,
        schema="cardbi_local_validation",
        control_user="cardbi_local_control",
        read_user="cardbi_local_read",
        worker_user="cardbi_local_worker",
        owner_ref="synthetic-owner",
        storage_root=storage,
        backup_root=backup,
        allowed_roots=(storage,),
    )


def arguments(target, action="backup-check"):
    return [
        action,
        "--listen-host",
        target.listen_host,
        "--listen-port",
        str(target.listen_port),
        "--database-host",
        target.database_host,
        "--database-port",
        str(target.database_port),
        "--schema",
        target.schema,
        "--control-user",
        target.control_user,
        "--read-user",
        target.read_user,
        "--worker-user",
        target.worker_user,
        "--owner-ref",
        target.owner_ref,
        "--storage-root",
        str(target.storage_root),
        "--backup-root",
        str(target.backup_root),
        "--allowed-root",
        str(target.allowed_roots[0]),
    ]


@pytest.mark.parametrize("action", ["backup-check", "start-check", "stop-check"])
def test_no_live_process_evidence_never_authorizes_action(checks, target, action):
    # Removing the missing-evidence gate must fail this assertion.
    result = checks.evaluate(action, target)
    assert result["code"] == "PROCESS_EVIDENCE_REQUIRED"
    assert result["status"] == "refused"
    assert result["execution_permitted"] is False
    assert result["path_checks"] == "passed"
    assert result["process_checks"] == "unverified"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("listen_host", "0.0.0.0"),
        ("listen_host", "localhost"),
        ("listen_host", "::1"),
        ("listen_port", 8080),
        ("listen_port", True),
        ("database_host", "localhost"),
        ("database_host", "192.0.2.1"),
        ("database_port", 0),
        ("database_port", 65536),
        ("schema", "cardbi_dev"),
        ("schema", "cardbi_test"),
        ("schema", "cardbi_local_"),
        ("schema", "cardbi_local_a;DROP"),
        ("control_user", "root"),
        ("read_user", "cardbi_local_control"),
        ("worker_user", "cardbi_local_migration"),
        ("owner_ref", ""),
        (
            "owner_ref",
            URL.create("mysql", username=SYNTHETIC_CREDENTIAL, host="localhost").render_as_string(
                hide_password=False
            ),
        ),
    ],
)
def test_rejects_out_of_scope_targets_before_filesystem(checks, target, field, value):
    # A widened endpoint/schema/identity policy must fail before any path inspection.
    def forbidden(path):
        pytest.fail("invalid target touched filesystem")

    result = checks.evaluate("start-check", replace(target, **{field: value}), inspect=forbidden)
    assert result["code"] == "TARGET_REFUSED"
    assert result["execution_permitted"] is False


@pytest.mark.parametrize(
    "kind", ["anchor", "shallow", "workspace", "relative", "traversal", "profile"]
)
def test_refuses_broad_or_sensitive_root_before_stat(checks, target, kind):
    roots = {
        "anchor": Path(target.storage_root.anchor),
        "shallow": Path(target.storage_root.anchor) / "Users" / "someone",
        "workspace": Path(target.storage_root.anchor) / "Projects" / "CardBI",
        "relative": Path("local-validation"),
        "traversal": target.storage_root / ".." / "other",
        "profile": target.storage_root / ".smartbiaic",
    }

    def forbidden(path):
        pytest.fail("unsafe root touched filesystem")

    root = roots[kind]
    result = checks.evaluate(
        "backup-check",
        replace(target, storage_root=root, allowed_roots=(root,)),
        inspect=forbidden,
    )
    assert result["code"] == "ROOT_REFUSED"


@pytest.mark.parametrize("kind", ["not_allowed", "same", "ancestor", "evidence", "missing", "file"])
def test_backup_target_must_be_existing_exact_narrow_directory(checks, target, tmp_path, kind):
    roots = {
        "not_allowed": tmp_path / "elsewhere",
        "same": target.storage_root,
        "ancestor": target.storage_root.parent,
        "evidence": target.storage_root / "evidence",
        "missing": target.storage_root / "missing",
        "file": target.backup_root,
    }
    if kind == "file":
        target.backup_root.rmdir()
        target.backup_root.write_text("synthetic file", encoding="utf-8")
    result = checks.evaluate("backup-check", replace(target, backup_root=roots[kind]))
    assert result["status"] == "refused"
    assert result["code"] in {"ROOT_REFUSED", "PATH_METADATA_REFUSED"}


@pytest.mark.parametrize("hazard", ["symlink", "reparse", "file", "denied", "missing"])
def test_unsafe_ancestor_is_not_followed_or_reported(checks, target, hazard):
    touched = []

    def metadata(path):
        touched.append(path)
        if path == target.storage_root.parent:
            if hazard == "denied":
                raise PermissionError("synthetic-password/secret-path")
            if hazard == "missing":
                raise FileNotFoundError("synthetic-password/secret-path")
            return SimpleNamespace(
                st_mode=stat.S_IFLNK
                if hazard == "symlink"
                else (stat.S_IFREG if hazard == "file" else stat.S_IFDIR),
                st_file_attributes=0x400 if hazard == "reparse" else 0,
            )
        return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0)

    result = checks.evaluate("backup-check", target, inspect=metadata)
    assert result["code"] == "PATH_METADATA_REFUSED"
    assert target.storage_root not in touched
    assert "synthetic-password" not in json.dumps(result)


def test_cli_never_echoes_bad_arguments_or_errors(checks, capsys):
    assert (
        checks.main(
            [
                "start",
                "--dsn",
                URL.create("mysql", host=SYNTHETIC_CREDENTIAL_2).render_as_string(
                    hide_password=False
                ),
            ]
        )
        == 2
    )
    output = capsys.readouterr()
    assert output.err == ""
    result = json.loads(output.out)
    assert result["code"] == "ARGUMENTS_REFUSED"
    assert "secret-value" not in output.out
    assert checks.main(["stop-check"]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "ARGUMENTS_REFUSED"


def test_cli_generated_target_requires_process_gate_and_reads_no_environment(
    checks, target, monkeypatch, capsys
):
    # Importing settings or consulting secrets would break this independent script.
    import os

    class NoEnvironment(dict):
        def __getitem__(self, key):
            pytest.fail("environment read")

        def get(self, *args):
            pytest.fail("environment read")

        def __iter__(self):
            pytest.fail("environment iteration")

    monkeypatch.setattr(os, "environ", NoEnvironment())
    assert checks.main(arguments(target)) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert output.err == ""
    assert result["code"] == "PROCESS_EVIDENCE_REQUIRED"
    assert str(target.storage_root) not in output.out
    assert target.schema not in output.out
    assert target.owner_ref not in output.out


def test_unknown_action_and_unexpected_failure_are_closed(checks, target, capsys, monkeypatch):
    assert checks.evaluate("kill", target)["code"] == "ACTION_REFUSED"

    def broken(*args, **kwargs):
        raise RuntimeError("secret-value")

    monkeypatch.setattr(checks, "evaluate", broken)
    assert checks.main(arguments(target)) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["code"] == "CHECK_UNAVAILABLE"
    assert "secret-value" not in output.out + output.err


@pytest.fixture
def empty_snapshot(checks):
    return checks.ProcessSnapshot(processes=(), listener_pids=(), complete=True)


@pytest.fixture
def owned_console(checks, target):
    identity = checks.ProcessIdentity(4242, 123456789, "console", target.owner_ref)
    return checks.ProcessDescriptor(identity, active_children=0, tree_complete=True)


@pytest.mark.parametrize("action", ["backup-check", "start-check"])
def test_quiescent_declarations_pass_only_checks_never_execution(
    checks, target, empty_snapshot, action
):
    # Returning success without manual gates, or permitting a lifecycle action, is a bug.
    result = checks.evaluate(action, target, snapshot=empty_snapshot)
    assert result["code"] == "CHECKS_PASSED"
    assert result["status"] == "passed_declared_checks"
    assert result["execution_permitted"] is False
    assert result["process_checks"] == "passed"
    assert "SEPARATELY_AUTHORIZED_LIFECYCLE_EXECUTION" in result["pending_gates"]
    assert "QUEUE_BUDGET_AND_UNKNOWN_EFFECT_REVIEW" in result["pending_gates"]


@pytest.mark.parametrize("action", ["backup-check", "start-check"])
def test_even_owned_running_process_blocks_backup_or_start(checks, target, owned_console, action):
    snapshot = checks.ProcessSnapshot((owned_console,), (4242,), True)
    assert checks.evaluate(action, target, snapshot=snapshot)["code"] == "DOMAIN_NOT_STOPPED"


def test_stop_requires_exact_pid_creation_role_and_owner(checks, target, owned_console):
    # Matching PID alone must not authorize inspection of a replacement process.
    target = replace(target, stop_target=owned_console.identity)
    snapshot = checks.ProcessSnapshot((owned_console,), (4242,), True)
    result = checks.evaluate("stop-check", target, snapshot=snapshot)
    assert result["code"] == "CHECKS_PASSED"
    assert result["execution_permitted"] is False
    assert "4242" not in json.dumps(result)


@pytest.mark.parametrize(
    ("field", "value"),
    [("pid", 4243), ("started_ns", 987654321), ("role", "worker"), ("owner_ref", "other")],
)
def test_stop_rejects_changed_process_identity(checks, target, owned_console, field, value):
    target = replace(target, stop_target=owned_console.identity)
    changed = replace(owned_console, identity=replace(owned_console.identity, **{field: value}))
    snapshot = checks.ProcessSnapshot((changed,), (), True)
    expected = "PROCESS_IDENTITY_UNKNOWN" if field == "owner_ref" else "PROCESS_TARGET_REFUSED"
    assert checks.evaluate("stop-check", target, snapshot=snapshot)["code"] == expected


@pytest.mark.parametrize(
    "case", ["no_target", "absent", "incomplete", "unknown_listener", "duplicate"]
)
def test_unknown_incomplete_or_ambiguous_processes_fail_closed(
    checks, target, owned_console, empty_snapshot, case
):
    target = replace(target, stop_target=owned_console.identity)
    snapshots = {
        "no_target": checks.ProcessSnapshot((owned_console,), (), True),
        "absent": empty_snapshot,
        "incomplete": checks.ProcessSnapshot((owned_console,), (), False),
        "unknown_listener": checks.ProcessSnapshot((owned_console,), (9999,), True),
        "duplicate": checks.ProcessSnapshot((owned_console, owned_console), (), True),
    }
    if case == "no_target":
        target = replace(target, stop_target=None)
    result = checks.evaluate("stop-check", target, snapshot=snapshots[case])
    assert (
        result["code"]
        == {
            "no_target": "PROCESS_TARGET_REFUSED",
            "absent": "PROCESS_TARGET_REFUSED",
            "incomplete": "PROCESS_EVIDENCE_REFUSED",
            "unknown_listener": "PROCESS_IDENTITY_UNKNOWN",
            "duplicate": "PROCESS_EVIDENCE_REFUSED",
        }[case]
    )
    assert result["execution_permitted"] is False


@pytest.mark.parametrize(
    ("field", "value"), [("active_children", 1), ("active_children", -1), ("tree_complete", False)]
)
def test_unclosed_process_tree_blocks_stop(checks, target, owned_console, field, value):
    target = replace(target, stop_target=owned_console.identity)
    descriptor = replace(owned_console, **{field: value})
    snapshot = checks.ProcessSnapshot((descriptor,), (), True)
    expected = "PROCESS_EVIDENCE_REFUSED" if value == -1 else "PROCESS_TREE_UNQUIESCENT"
    assert checks.evaluate("stop-check", target, snapshot=snapshot)["code"] == expected


@pytest.mark.parametrize(
    ("field", "value"),
    [("pid", 0), ("pid", True), ("started_ns", 0), ("role", "python"), ("role", "source")],
)
def test_invalid_process_descriptors_cannot_become_ownership_proof(
    checks, target, owned_console, field, value
):
    identity = replace(owned_console.identity, **{field: value})
    target = replace(target, stop_target=identity)
    snapshot = checks.ProcessSnapshot((replace(owned_console, identity=identity),), (), True)
    expected = "PROCESS_IDENTITY_UNKNOWN" if field == "role" else "PROCESS_EVIDENCE_REFUSED"
    assert checks.evaluate("stop-check", target, snapshot=snapshot)["code"] == expected


def test_worker_cannot_claim_console_listener(checks, target, owned_console):
    worker = replace(owned_console, identity=replace(owned_console.identity, role="worker"))
    target = replace(target, stop_target=worker.identity)
    snapshot = checks.ProcessSnapshot((worker,), (4242,), True)
    assert (
        checks.evaluate("stop-check", target, snapshot=snapshot)["code"]
        == "PROCESS_IDENTITY_UNKNOWN"
    )


def test_owned_worker_without_listener_is_an_explicit_stop_target(checks, target, owned_console):
    worker = replace(owned_console, identity=replace(owned_console.identity, role="worker"))
    target = replace(target, stop_target=worker.identity)
    snapshot = checks.ProcessSnapshot((worker,), (), True)
    result = checks.evaluate("stop-check", target, snapshot=snapshot)
    assert result["code"] == "CHECKS_PASSED"
    assert result["execution_permitted"] is False


@pytest.mark.parametrize("action", ["backup-check", "start-check", "stop-check"])
def test_generated_files_and_processes_are_never_mutated(
    checks, target, empty_snapshot, monkeypatch, action
):
    # Accidental backup/read/launch/kill paths must fail rather than touch even synthetic data.
    import builtins
    import os
    import socket
    import subprocess

    marker = target.storage_root / ".env"
    marker.write_text("synthetic-secret", encoding="utf-8")
    before = marker.stat()

    def forbidden(*args, **kwargs):
        pytest.fail("precheck attempted content access, enumeration or mutation")

    with monkeypatch.context() as guard:
        guard.setattr(builtins, "open", forbidden)
        guard.setattr(Path, "open", forbidden)
        guard.setattr(os, "scandir", forbidden)
        guard.setattr(os, "listdir", forbidden)
        guard.setattr(os, "kill", forbidden)
        guard.setattr(os, "mkdir", forbidden)
        guard.setattr(os, "unlink", forbidden)
        guard.setattr(subprocess, "Popen", forbidden)
        guard.setattr(socket, "socket", forbidden)
        checks.evaluate(action, target, snapshot=empty_snapshot)
    assert marker.stat().st_mtime_ns == before.st_mtime_ns
    assert marker.read_text(encoding="utf-8") == "synthetic-secret"
    assert list(target.backup_root.iterdir()) == []


@pytest.mark.parametrize(
    "suffix", ["child:stream", "child.", "child ", ".env", ".git", "CON", "nul.txt"]
)
def test_windows_alias_and_secret_paths_are_rejected_lexically(checks, target, suffix):
    root = target.storage_root / suffix

    def forbidden(path):
        pytest.fail("invalid path inspected")

    result = checks.evaluate(
        "backup-check", replace(target, storage_root=root, allowed_roots=(root,)), inspect=forbidden
    )
    assert result["code"] == "ROOT_REFUSED"


def test_disjoint_explicit_backup_root_is_supported(checks, target, tmp_path, empty_snapshot):
    backup = tmp_path / "independent-backup"
    backup.mkdir()
    target = replace(target, backup_root=backup, allowed_roots=(target.storage_root, backup))
    assert (
        checks.evaluate("backup-check", target, snapshot=empty_snapshot)["code"] == "CHECKS_PASSED"
    )


@pytest.mark.parametrize("bad", [["--execute", "yes"], ["--schema", "secret-value"], ["--s", "x"]])
def test_cli_rejects_execution_duplicate_and_abbreviated_flags(checks, target, capsys, bad):
    assert checks.main(arguments(target) + bad) == 2
    output = capsys.readouterr()
    assert json.loads(output.out)["code"] == "ARGUMENTS_REFUSED"
    assert output.err == "" and "secret-value" not in output.out


def test_cli_stop_requires_explicit_target_and_never_accepts_descriptors(checks, target, capsys):
    assert checks.main(arguments(target, "stop-check")) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "ARGUMENTS_REFUSED"
    args = arguments(target, "stop-check") + [
        "--process-role",
        "console",
        "--pid",
        "4242",
        "--started-ns",
        "123456789",
    ]
    assert checks.main(args) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "PROCESS_EVIDENCE_REQUIRED"
    assert checks.main(args + ["--process-snapshot", "synthetic.json"]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "ARGUMENTS_REFUSED"


@pytest.mark.parametrize("action", ["backup-check", "start-check", "stop-check"])
def test_unknown_port_occupant_refused_without_process_descriptor(checks, target, action):
    snapshot = checks.ProcessSnapshot((), (9999,), True)
    assert checks.evaluate(action, target, snapshot=snapshot)["code"] == "PROCESS_IDENTITY_UNKNOWN"


@pytest.mark.parametrize(
    "kind", ["too_many", "duplicate_listeners", "noninteger_pid", "nonboolean_complete"]
)
def test_process_inventory_must_be_bounded_and_unambiguous(checks, target, kind):
    snapshots = {
        "too_many": checks.ProcessSnapshot((), tuple(range(1, 10)), True),
        "duplicate_listeners": checks.ProcessSnapshot((), (4242, 4242), True),
        "noninteger_pid": checks.ProcessSnapshot((), (True,), True),
        "nonboolean_complete": checks.ProcessSnapshot((), (), 1),
    }
    assert (
        checks.evaluate("start-check", target, snapshot=snapshots[kind])["code"]
        == "PROCESS_EVIDENCE_REFUSED"
    )


def test_stat_work_is_bounded_to_explicit_ancestors(checks, target, empty_snapshot):
    visited = []

    def metadata(path):
        visited.append(path)
        return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0)

    result = checks.evaluate("start-check", target, snapshot=empty_snapshot, inspect=metadata)
    assert result["code"] == "CHECKS_PASSED"
    assert len(visited) == len(set(visited))
    assert set(visited) == {*target.backup_root.parents, target.backup_root}


def test_literal_unc_and_device_targets_rejected_without_stat(checks, target):
    def forbidden(path):
        pytest.fail("network/device path inspected")

    for root in (Path("//server/share/local-validation"), Path("//?/C:/private/local-validation")):
        result = checks.evaluate(
            "backup-check",
            replace(target, storage_root=root, allowed_roots=(root,)),
            inspect=forbidden,
        )
        assert result["code"] == "ROOT_REFUSED"


def test_start_and_backup_do_not_accept_stop_targets(checks, target, empty_snapshot, owned_console):
    target = replace(target, stop_target=owned_console.identity)
    for action in ("backup-check", "start-check"):
        result = checks.evaluate(action, target, snapshot=empty_snapshot)
        assert result["code"] == "TARGET_REFUSED"
