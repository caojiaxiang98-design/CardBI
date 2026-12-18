"""Default validator boundaries with injected metadata; no database connections."""

from contextlib import contextmanager
import os
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import make_url

from cardbi.local_validation.dashboard import qualification_validation as v
from cardbi.local_validation.storage import LocalPreflight
from tests.helpers.local_validation import principal
from tests.unit.local_validation.dashboard.test_qualification import acl
from tests.unit.local_validation.dashboard.test_qualification_grants import worker_rows
from tests.unit.local_validation.test_storage import synthetic_settings


def test_cached_source_ignores_directory_content_timestamps_but_not_file_changes(tmp_path):
    settings = synthetic_settings(tmp_path)
    captured = v._CapturedSource(settings, acl)
    assert captured.current()
    # Ordinary sibling writes change parent timestamps without replacing a boundary.
    for directory in (tmp_path, settings.profile_root, settings.profile_root / '.smartbiaic'):
        stamp = directory.stat()
        os.utime(directory, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 10_000_000))
    assert captured.current()
    settings.executable.write_bytes(b'changed synthetic executable')
    assert not captured.current()


def test_cached_source_rejects_directory_identity_change(tmp_path):
    settings = synthetic_settings(tmp_path)
    captured = v._CapturedSource(settings, acl)
    root = settings.profile_root
    root.rename(root.with_name('old-home'))
    root.mkdir()
    assert not captured.current()


def test_real_default_validation_keeps_preflight_generation_and_current_reads_no_bodies(
    tmp_path, monkeypatch
):
    settings = synthetic_settings(tmp_path)
    calls = []

    def preflight(actual, **kwargs):
        assert actual is settings and kwargs["acl_reader"] is acl
        calls.append("preflight")
        return LocalPreflight(True, "real-profile-generation", "a" * 64, "b" * 64, 0, 10**10)

    @contextmanager
    def profile(actual, **kwargs):
        calls.append("profile")
        yield SimpleNamespace(
            binding_generation="real-profile-generation",
            account_key="cardbi-v220",
            assert_identity=lambda: None,
        )

    def database(actual, engine):
        assert actual is settings
        calls.append("schema-and-own-grants")
        return "a" * 64, "b" * 64

    monkeypatch.setattr(v, "preflight_local", preflight)
    monkeypatch.setattr(v, "hold_local_profile", profile)
    monkeypatch.setattr(v, "_database_facts", database)
    facts = v.validate_qualification(settings, object(), principal(), "worker", acl)
    assert calls == ["preflight", "profile", "schema-and-own-grants"]
    assert facts.binding_generation == "real-profile-generation"
    # This catches a heartbeat implementation that reparses/hashes profile bodies.
    monkeypatch.setattr(
        type(settings.profile_root), "open", lambda *a, **k: pytest.fail("body read during current")
    )
    assert facts.current()
    config = settings.profile_root / ".smartbiaic" / "config.json"
    config.rename(config.with_name("changed.json"))
    assert not facts.current()
    assert calls == ["preflight", "profile", "schema-and-own-grants"]


def test_default_database_validation_calls_every_exact_shape_and_own_grants(tmp_path, monkeypatch):
    settings = synthetic_settings(tmp_path)
    tables = v._tables()
    names = {t.name for t in tables}
    assert len([n for n in names if n.startswith("local_dashboard_")]) == 24
    captured = []
    drift = [False]
    role = ["NONE"]

    class Rows:
        def __init__(self, rows):
            self.rows = rows

        def one(self):
            return self.rows[0]

        def scalars(self):
            return self

        def all(self):
            return self.rows

        def __iter__(self):
            return iter(self.rows)

    class Connection:
        dialect = mysql.dialect()
        dialect.server_version_info = (8, 4, 0)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement):
            sql = str(statement)
            captured.append(sql)
            if "CURRENT_USER" in sql and "SELECT" in sql:
                return Rows([("cardbi_local_worker@localhost", role[0], "cardbi_local_validation")])
            if sql.startswith("SHOW GRANTS"):
                return Rows([(row,) for row in worker_rows()])
            return Rows(["20261105_l06"])

    def check(connection, table):
        captured.append(table.name)
        if drift[0] and table.name == "local_dashboard_dataset":
            raise RuntimeError("synthetic incompatible actual schema")

    monkeypatch.setattr(
        v,
        "_migration_validator",
        lambda: SimpleNamespace(
            _assert_table=check, _baseline=SimpleNamespace(_assert_existing_table=check)
        ),
    )
    monkeypatch.setattr(
        v,
        "inspect",
        lambda _: SimpleNamespace(
            get_table_names=lambda: list(names | {"local_alembic_version"}),
            get_indexes=lambda _: [],
        ),
    )
    monkeypatch.setattr(v, "_qualify_lock_columns", lambda _: captured.append("lock-column-shape"))
    engine = SimpleNamespace(url=make_url(settings.worker_dsn), connect=Connection)
    assert engine.url.database == "cardbi_local_validation"
    first = v._database_facts(settings, engine)
    assert len(first[0]) == len(first[1]) == 64
    assert names <= set(captured)
    assert "lock-column-shape" in captured
    assert not any(
        s.startswith(("UPDATE", "INSERT", "DELETE", "CREATE", "GRANT ")) for s in captured
    )
    role[0] = "`powerful_role`@`%`"
    with pytest.raises(ValueError):
        v._database_facts(settings, engine)
    role[0] = "NONE"
    drift[0] = True
    with pytest.raises(RuntimeError):
        v._database_facts(settings, engine)
