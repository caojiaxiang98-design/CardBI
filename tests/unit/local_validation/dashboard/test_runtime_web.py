"""Inert dashboard composition using synthetic settings, never a configured runtime."""

from importlib import import_module

import pytest
from sqlalchemy.engine import Engine
from fastapi.testclient import TestClient

from cardbi.local_validation.settings import LocalReportReadSettings
from tests.contract.test_local_api import settings, _MemoryLoop, WRITE
from tests.helpers.local_validation import principal


def test_configuration_is_explicit_redacted_and_not_source_configuration():
    module = import_module("cardbi.local_validation.dashboard.runtime_web")
    config = module.DashboardWebConfiguration.from_env({"CARDBI_DASHBOARD_CURSOR_KEY": "ab" * 32})
    assert config.cursor_key == bytes.fromhex("ab" * 32)
    assert "abab" not in repr(config)
    assert not hasattr(config, "worker_dsn")
    for value in (None, "", "a" * 63, "AB" * 32, "g" * 64, " " + "ab" * 32):
        with pytest.raises(ValueError, match="DASHBOARD_SETTINGS_INVALID"):
            module.DashboardWebConfiguration.from_env(
                {} if value is None else {"CARDBI_DASHBOARD_CURSOR_KEY": value}
            )


def test_enabled_console_is_lazy_and_role_isolated(tmp_path, monkeypatch):
    module = import_module("cardbi.local_validation.dashboard.runtime_web")
    cli = import_module("cardbi.local_validation.cli")
    monkeypatch.setattr(Engine, "connect", lambda *a, **k: pytest.fail("SQL during construction"))
    monkeypatch.setattr(
        module.DashboardQualificationReader, "current", lambda *a: pytest.fail("qualification read")
    )
    read = LocalReportReadSettings(tmp_path, tmp_path / "reports")
    runtime = cli.build_console(
        settings(), read, principal(), dashboard=module.DashboardWebConfiguration(b"x" * 32)
    )
    try:
        with TestClient(
            runtime.app,
            base_url="http://127.0.0.1:8091",
            backend_options={"loop_factory": _MemoryLoop},
        ) as client:
            client.headers.update(WRITE)
            for path in ("query", "collect", "analysis-builds", "archives"):
                assert client.post("/api/v1/local-validation/dashboard/" + path).status_code == 401
        assert len(runtime.engines) == 2
        assert all(engine.url.username != "cardbi_local_worker" for engine in runtime.engines)
    finally:
        runtime.close()


def test_legacy_console_keeps_dashboard_endpoints_absent(tmp_path):
    cli = import_module("cardbi.local_validation.cli")
    runtime = cli.build_console(
        settings(), LocalReportReadSettings(tmp_path, tmp_path / "reports"), principal()
    )
    try:
        with TestClient(
            runtime.app,
            base_url="http://127.0.0.1:8091",
            backend_options={"loop_factory": _MemoryLoop},
        ) as client:
            client.headers.update(WRITE)
            assert client.post("/api/v1/local-validation/dashboard/query").status_code == 404
    finally:
        runtime.close()


def test_dashboard_flag_loads_only_its_explicit_web_configuration(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    import uvicorn
    from cardbi.local_validation.settings import LocalWebSettings

    module = import_module("cardbi.local_validation.dashboard.runtime_web")
    cli = import_module("cardbi.local_validation.cli")
    config = module.DashboardWebConfiguration(b"x" * 32)
    calls = []
    runtime = SimpleNamespace(
        app=object(),
        close=lambda: None,
        services=SimpleNamespace(
            sessions=SimpleNamespace(take_bootstrap_for_terminal=lambda: "synthetic")
        ),
    )
    monkeypatch.setattr(
        module.DashboardWebConfiguration, "from_env", classmethod(lambda cls: config)
    )
    monkeypatch.setattr(LocalWebSettings, "from_env", classmethod(lambda cls: settings()))
    monkeypatch.setattr(
        LocalReportReadSettings,
        "from_env",
        classmethod(lambda cls: LocalReportReadSettings(tmp_path, tmp_path / "reports")),
    )
    monkeypatch.setattr(cli, "build_console", lambda *a, **k: calls.append(k) or runtime)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        sys,
        "argv",
        ["local", "--actor-ref", "admin", "--institution-id", "100570000001", "--dashboard"],
    )
    cli.main_console()
    assert calls == [{"dashboard": config}]
