"""Synthetic fixed-file qualification, never configured preflight or SQL."""

from dataclasses import replace
import importlib
import json

import pytest

from cardbi.local_validation.settings import LocalReportReadSettings
from cardbi.local_validation.storage import LocalAclEvidence
from tests.helpers.local_validation import NOW, principal
from tests.unit.local_validation.test_storage import synthetic_settings


def modules():
    spec = importlib.util.find_spec("cardbi.local_validation.dashboard.qualification")
    assert spec is not None, "concrete qualification provider is missing"
    return importlib.import_module(spec.name)


def acl(path):
    s = path.lstat()
    return LocalAclEvidence((s.st_dev, s.st_ino), True, True, False, True, "c" * 64)


class Mutex:
    def __init__(self, _):
        self.active = False

    def acquire(self):
        self.active = True
        return True

    def release(self):
        self.active = False


def pair(tmp_path, validator=None):
    q = modules()
    settings = synthetic_settings(tmp_path)
    (settings.storage_root / "dashboard-qualification").mkdir()
    reads = LocalReportReadSettings(settings.storage_root, settings.storage_root / "reports")
    reader = q.DashboardQualificationReader(reads, "synthetic-domain", acl_reader=acl)
    calls = []
    drift = [False]

    def validate(settings, engine, actor, worker, acl_reader):
        calls.append((settings, engine, actor, worker))
        assert reader.current() is None, "old qualification must be invalidated FIRST"
        if validator:
            validator()
        return q.QualificationFacts(
            "actual-profile-generation",
            "a" * 64,
            "b" * 64,
            lambda: not drift[0],
        )

    writer = q.DashboardQualificationWriter(
        settings,
        object(),
        principal(),
        "synthetic-worker",
        data_domain="synthetic-domain",
        acl_reader=acl,
        validator=validate,
        mutex_factory=Mutex,
    )
    return q, reader, writer, calls, drift, settings


def test_constructor_inert_cross_process_reader_and_restart_nonce(tmp_path):
    q, reader, writer, calls, _, settings = pair(tmp_path)
    assert calls == [] and writer.current() is None and reader.current() is None
    first = writer.qualify(NOW)
    assert first.binding.binding_generation == "actual-profile-generation"
    assert reader.current() == first == writer.current()
    second = writer.qualify(NOW)  # even equal fake clocks must retire old heartbeat
    assert second.binding.binding_sha256 != first.binding.binding_sha256
    assert second.binding.generation_sha256 != first.binding.generation_sha256
    assert reader.current() == second
    fresh = q.DashboardQualificationReader(
        LocalReportReadSettings(settings.storage_root, settings.storage_root / "reports"),
        "synthetic-domain",
        acl_reader=acl,
    )
    assert fresh.current() == second and len(calls) == 2
    content = (settings.storage_root / "dashboard-qualification" / "record.json").read_bytes()
    for secret in (b"password", b"mysql", b"synthetic.exe", str(tmp_path).encode(), b"config.json"):
        assert secret not in content


def test_failed_refresh_leaves_unqualified_and_never_falls_back(tmp_path):
    broken = [False]

    def validate():
        if broken[0]:
            raise ValueError("secret physical path and password")

    _, reader, writer, _, _, _ = pair(tmp_path, validate)
    writer.qualify(NOW)
    broken[0] = True
    with pytest.raises(ValueError, match="^LOCAL_QUALIFICATION_UNAVAILABLE$"):
        writer.qualify(NOW)
    assert reader.current() is None and writer.current() is None


def test_current_drift_and_reader_never_requalifies(tmp_path):
    _, reader, writer, calls, drift, _ = pair(tmp_path)
    writer.qualify(NOW)
    for _ in range(3):
        assert reader.current() is not None and writer.current() is not None
    assert len(calls) == 1
    drift[0] = True
    assert writer.current() is None
    # Web sees qualified metadata only; heartbeat + worker confirmation are separate gates.
    assert reader.current() is not None and len(calls) == 1


@pytest.mark.parametrize(
    "mutation",
    ["missing", "duplicate", "unknown", "domain", "version", "utc", "hash", "bool", "large"],
)
def test_reader_closed_record_failures(tmp_path, mutation):
    _, reader, writer, _, _, settings = pair(tmp_path)
    writer.qualify(NOW)
    path = settings.storage_root / "dashboard-qualification" / "record.json"
    raw = path.read_bytes()
    obj = json.loads(raw)
    if mutation == "missing":
        path.unlink()
    elif mutation == "duplicate":
        path.write_bytes(raw[:-1] + b',"version":"duplicate"}')
    elif mutation == "large":
        path.write_bytes(b" " * 16385)
    else:
        if mutation == "unknown":
            obj["path"] = "arbitrary"
        if mutation == "domain":
            obj["domain_sha256"] = "0" * 64
        if mutation == "version":
            obj["version"] = "future"
        if mutation == "utc":
            obj["verified_at"] = "2026-10-19T00:00:00"
        if mutation == "hash":
            obj["binding"]["schema_sha256"] = "not-a-hash"
        if mutation == "bool":
            obj["qualified"] = 1
        path.write_text(json.dumps(obj), encoding="utf8")
    assert reader.current() is None and writer.current() is None


def test_acl_replacement_and_write_failure_are_closed(tmp_path, monkeypatch):
    q, reader, writer, _, _, settings = pair(tmp_path)
    first = writer.qualify(NOW)
    other = q.DashboardQualificationReader(reader.settings, "other-domain", acl_reader=acl)
    assert other.current() is None
    unsafe = q.DashboardQualificationReader(
        reader.settings,
        "synthetic-domain",
        acl_reader=lambda p: replace(acl(p), untrusted_writers=True),
    )
    assert unsafe.current() is None
    # Readers release target handles: later atomic replacement must succeed.
    assert reader.current() == first
    files = importlib.import_module("cardbi.local_validation.dashboard.qualification_files")
    original = files._replace
    calls = []

    def fail_second(source, target):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("secret")
        original(source, target)

    monkeypatch.setattr(files, "_replace", fail_second)
    with pytest.raises(ValueError, match="^LOCAL_QUALIFICATION_UNAVAILABLE$"):
        writer.qualify(NOW)
    assert reader.current() is None and writer.current() is None
    assert not list((settings.storage_root / "dashboard-qualification").glob("*.pending"))


def test_reader_rejects_hardlink_and_unqualified_without_profile_reads(tmp_path):
    import os

    _, reader, writer, _, _, settings = pair(tmp_path)
    writer.qualify(NOW)
    path = settings.storage_root / "dashboard-qualification" / "record.json"
    try:
        os.link(path, path.with_name("synthetic-link"))
    except OSError:
        pytest.skip("native hardlink creation unavailable; no ACL repair")
    assert reader.current() is None


def test_production_default_cannot_use_db_ready_or_an_injected_hash(tmp_path, monkeypatch):
    q, _, _, _, _, settings = pair(tmp_path)
    seen = []

    def stop(*args, **kwargs):
        seen.append("preflight")
        raise ValueError("synthetic stop before database")

    validation = importlib.import_module(
        "cardbi.local_validation.dashboard.qualification_validation"
    )
    monkeypatch.setattr(validation, "preflight_local", stop)
    writer = q.DashboardQualificationWriter(
        settings,
        object(),
        principal(),
        "synthetic-worker",
        data_domain="synthetic-domain",
        acl_reader=acl,
        mutex_factory=Mutex,
    )
    assert seen == [] and writer.current() is None
    with pytest.raises(ValueError, match="LOCAL_QUALIFICATION_UNAVAILABLE"):
        writer.qualify(NOW)
    assert seen == ["preflight"]


def test_native_exclusion_is_bounded_distinct_and_thread_affine(tmp_path, monkeypatch):
    files = importlib.import_module("cardbi.local_validation.dashboard.qualification_files")
    calls = []
    status = [0]

    class Function:
        def __init__(self, name, result):
            self.name, self.result = name, result

        def __call__(self, *args):
            calls.append((self.name, args))
            return self.result() if callable(self.result) else self.result

    class Kernel:
        CreateMutexW = Function("create", 123)
        WaitForSingleObject = Function("wait", lambda: status[0])
        ReleaseMutex = Function("release", True)
        CloseHandle = Function("close", True)

    monkeypatch.setattr(files.ctypes, "WinDLL", lambda *a, **k: Kernel())
    monkeypatch.setattr(files.os, "name", "nt")
    lock = files.NativeQualificationMutex(tmp_path)
    assert lock.acquire()
    assert calls[0][1][2].startswith("Global\\CardBI.DashboardQualification.")
    assert calls[1] == ("wait", (123, 250))
    monkeypatch.setattr(files, "get_ident", lambda: -1)
    with pytest.raises(ValueError):
        lock.release()
    assert not any(c[0] == "release" for c in calls)
    monkeypatch.undo()
    # No real native handle exists: finish under the injected thread/Kernel facts.
    lock._thread = files.get_ident()
    lock.release()
    assert calls[-2:] == [("release", (123,)), ("close", (123,))]
    status[0] = 0x80
    monkeypatch.setattr(files.ctypes, "WinDLL", lambda *a, **k: Kernel())
    monkeypatch.setattr(files.os, "name", "nt")
    assert not files.NativeQualificationMutex(tmp_path).acquire()
    assert calls[-2:] == [("release", (123,)), ("close", (123,))]

    def native_failure():
        raise OSError("synthetic native wait failure")

    Kernel.WaitForSingleObject.result = native_failure
    assert not files.NativeQualificationMutex(tmp_path).acquire()
    assert calls[-1] == ("close", (123,))


def test_protected_root_and_simulated_hardlink_denials_do_not_need_acl_repair(
    tmp_path, monkeypatch
):
    q, reader, writer, _, _, _ = pair(tmp_path)
    writer.qualify(NOW)
    unsafe = q.DashboardQualificationReader(
        reader.settings,
        "synthetic-domain",
        acl_reader=lambda p: replace(acl(p), protected=False),
    )
    assert unsafe.current() is None
    files = importlib.import_module("cardbi.local_validation.dashboard.qualification_files")
    original = files._metadata

    def linked(path):
        result = original(path)
        return (*result[:6], 2) if path.name == "record.json" else result

    monkeypatch.setattr(files, "_metadata", linked)
    assert reader.current() is None


def test_bad_qualification_facts_are_not_boolean_hash_authority(tmp_path):
    q, reader, writer, _, _, _ = pair(tmp_path)
    writer._validator = lambda *a: True
    with pytest.raises(ValueError):
        writer.qualify(NOW)
    assert reader.current() is None
    writer._validator = lambda *a: q.QualificationFacts(
        "generation", "a" * 64, "b" * 64, lambda: False
    )
    with pytest.raises(ValueError):
        writer.qualify(NOW)
    assert writer.current() is None and reader.current() is None


@pytest.mark.parametrize(
    "worker", ["mysql://user:password@host", "C:/private/profile", "run command", "x\ud800"]
)
def test_worker_ref_cannot_serialize_paths_credentials_or_commands(tmp_path, worker):
    _, reader, writer, calls, _, _ = pair(tmp_path)
    writer._worker = worker
    with pytest.raises(ValueError):
        writer.qualify(NOW)
    assert calls == [] and reader.current() is None


def test_writer_cache_binds_live_record_identity_not_only_equal_decoded_hashes(tmp_path):
    _, reader, writer, _, _, settings = pair(tmp_path)
    writer.qualify(NOW)
    path = settings.storage_root / "dashboard-qualification" / "record.json"
    raw = path.read_bytes()
    # Same safe record bytes in a different file object are not this Writer's hold.
    path.rename(path.with_name("old-synthetic-record"))
    path.write_bytes(raw)
    assert writer.current() is None
    assert reader.current() is not None  # Web independently verifies the protected record.


def test_reparse_denial_occurs_before_open_and_missing_namespace_is_not_created(
    tmp_path, monkeypatch
):
    q, reader, writer, _, _, settings = pair(tmp_path)
    writer.qualify(NOW)
    files = importlib.import_module("cardbi.local_validation.dashboard.qualification_files")
    original = files._no_links

    def reparse(path):
        if path.name == "record.json":
            raise OSError("synthetic reparse boundary")
        original(path)

    monkeypatch.setattr(files, "_no_links", reparse)
    monkeypatch.setattr(
        files, "_open_executable_lease", lambda *a: pytest.fail("opened rejected path")
    )
    assert reader.current() is None
    child = settings.storage_root / "dashboard-qualification"
    # Rename instead of recursive cleanup; only newly created synthetic files involved.
    child.rename(child.with_name("owned-old-qualification"))
    assert (
        q.DashboardQualificationReader(
            reader.settings, "synthetic-domain", acl_reader=acl
        ).current()
        is None
    )
    assert not child.exists()
