"""CLI argument/help and construction checks; never starts either runtime."""

from importlib import import_module
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from cardbi.local_validation.settings import LocalSettings, LocalReportReadSettings
from tests.contract.test_local_api import settings
from tests.helpers.local_validation import principal

from sqlalchemy import URL

SYNTHETIC_CREDENTIAL = "synthetic"


@pytest.mark.parametrize("name", ["main_console", "main_worker"])
def test_help_does_not_load_settings_or_runtime(name, monkeypatch, capsys):
    cli = import_module("cardbi.local_validation.cli")
    monkeypatch.setattr(sys, "argv", ["local", "--help"])
    monkeypatch.setattr(cli, "build_console", lambda *a: pytest.fail("runtime constructed"))
    monkeypatch.setattr(cli, "build_worker", lambda *a: pytest.fail("runtime constructed"))
    with pytest.raises(SystemExit) as caught:
        getattr(cli, name)()
    assert caught.value.code == 0
    assert "--actor-ref" in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["--host", "--port", "--mode", "--profile", "--account"])
def test_cli_has_no_browser_or_source_override_flags(flag, monkeypatch):
    cli = import_module("cardbi.local_validation.cli")
    monkeypatch.setattr(
        sys,
        "argv",
        ["local", "--actor-ref", "admin", "--institution-id", "100570000001", flag, "evil"],
    )
    with pytest.raises(SystemExit) as caught:
        cli.main_console()
    assert caught.value.code == 2


def test_console_construction_is_lazy_without_worker_settings(tmp_path, monkeypatch):
    cli = import_module("cardbi.local_validation.cli")
    from sqlalchemy.engine import Engine

    monkeypatch.setattr(Engine, "connect", lambda *a, **k: pytest.fail("SQL connection"))
    read = LocalReportReadSettings(tmp_path, tmp_path / "reports")
    runtime = cli.build_console(settings(), read, principal())
    assert runtime.app is not None
    assert not hasattr(runtime.services, "worker")
    assert not hasattr(runtime.services, "settings")
    assert runtime.engines[0] is not runtime.engines[1]
    authority = runtime.services.console._controls._authority
    assert authority is not None
    assert authority.current_principal(principal().actor_ref) == principal()
    from cardbi.local_validation.repository import LocalRepositoryError

    with pytest.raises(LocalRepositoryError):
        authority.current_principal("other-actor")
    runtime.close()


def test_actual_worker_constructor_graph_is_lazy_and_role_isolated(tmp_path, monkeypatch):
    cli = import_module("cardbi.local_validation.cli")
    from sqlalchemy.engine import Engine

    monkeypatch.setattr(Engine, "connect", lambda *a, **k: pytest.fail("SQL connection"))
    base = settings()
    worker_settings = LocalSettings(
        base.control_dsn,
        base.read_dsn,
        URL.create(
            "mysql+pymysql",
            username="cardbi_local_worker",
            password=SYNTHETIC_CREDENTIAL,
            host="127.0.0.1",
            port=3306,
            database="cardbi_local_test",
        ).render_as_string(hide_password=False),
        tmp_path / "binary" / "synthetic.exe",
        "a" * 64,
        tmp_path / "binary" / "capability.json",
        "b" * 64,
        tmp_path / "profile",
        tmp_path / "storage",
        "binding",
    )
    runtime = cli.build_worker(worker_settings, principal(), "worker1")
    from cardbi.local_validation.worker import LocalWorker

    assert type(runtime.worker) is LocalWorker
    assert runtime.worker._recovery._authority is runtime.worker._coordinator._authority
    assert not hasattr(runtime.worker._recovery, "_runner")
    assert (
        runtime.worker._queries._authority.current_principal(principal().actor_ref) == principal()
    )
    with pytest.raises(Exception):
        runtime.worker._queries._authority.current_principal("stored-other-actor")
    runtime.close()


def test_console_does_not_promote_nonadmin_configuration(tmp_path):
    cli = import_module("cardbi.local_validation.cli")
    from cardbi.contracts.access import ApplicationRole

    actor = replace(principal(), role=ApplicationRole.ANALYST)
    with pytest.raises(ValueError):
        cli.build_console(
            settings(), LocalReportReadSettings(tmp_path, tmp_path / "reports"), actor
        )


def test_console_terminal_bootstrap_once_and_exact_binding_without_startup(
    tmp_path, monkeypatch, capsys
):
    cli = import_module("cardbi.local_validation.cli")
    from cardbi.local_validation.security import LocalSessionAuthenticator
    from cardbi.local_validation.settings import LocalWebSettings
    import uvicorn

    sessions = LocalSessionAuthenticator(
        actor_ref=principal().actor_ref,
        institution_ids=principal().institution_ids,
        allowed_institution_ids=principal().institution_ids,
        token_factory=lambda: "b" * 43,
    )
    closed = []
    runtime = SimpleNamespace(
        app=object(), services=SimpleNamespace(sessions=sessions), close=lambda: closed.append(True)
    )
    monkeypatch.setattr(cli, "build_console", lambda *a: runtime)
    monkeypatch.setattr(LocalWebSettings, "from_env", classmethod(lambda cls: settings()))
    read = LocalReportReadSettings(tmp_path, tmp_path / "reports")
    monkeypatch.setattr(LocalReportReadSettings, "from_env", classmethod(lambda cls: read))
    monkeypatch.setattr(
        sys,
        "argv",
        ["local", "--actor-ref", principal().actor_ref, "--institution-id", "100570000001"],
    )
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls.append(kw))
    cli.main_console()
    assert capsys.readouterr().out.count("b" * 43) == 1
    assert calls[0]["host"] == "127.0.0.1" and calls[0]["port"] == 8091
    assert calls[0]["proxy_headers"] is False and calls[0]["access_log"] is False
    assert calls[0]["workers"] == 1
    assert closed == [True]
    with pytest.raises(Exception):
        sessions.take_bootstrap_for_terminal()


def test_runtime_engine_has_explicit_strict_utc_bounded_session_configuration(monkeypatch):
    cli = import_module("cardbi.local_validation.cli")
    import sqlalchemy

    captured = []
    marker = object()

    def engine(*args, **kwargs):
        captured.append(kwargs)
        return marker

    monkeypatch.setattr(sqlalchemy, "create_engine", engine)
    assert cli._engine(settings().control_dsn) is marker
    options = captured[0]
    assert options["hide_parameters"] is True and options["max_overflow"] == 0
    assert options["isolation_level"] == "READ COMMITTED"
    args = options["connect_args"]
    assert args["connect_timeout"] == args["read_timeout"] == args["write_timeout"] == 2
    assert "STRICT_TRANS_TABLES" in args["init_command"] and "+00:00" in args["init_command"]
