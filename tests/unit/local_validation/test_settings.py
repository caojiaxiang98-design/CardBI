"""Local configuration has no implicit database, account or credential fallback."""

from dataclasses import replace
from pathlib import Path

import pytest

from cardbi.local_validation.settings import LocalSettings, LocalSettingsError

from sqlalchemy import URL

SYNTHETIC_CREDENTIAL = "synthetic"
SYNTHETIC_CREDENTIAL_2 = "private"


def environment(root: Path) -> dict[str, str]:
    return {
        "CARDBI_LOCAL_CONTROL_DSN": URL.create(
            "mysql+pymysql",
            username="cardbi_local_control",
            password=SYNTHETIC_CREDENTIAL,
            host="127.0.0.1",
            port=3307,
            database="cardbi_local_validation",
        ).render_as_string(hide_password=False),
        "CARDBI_LOCAL_READ_DSN": URL.create(
            "mysql+pymysql",
            username="cardbi_local_read",
            password=SYNTHETIC_CREDENTIAL,
            host="127.0.0.1",
            port=3307,
            database="cardbi_local_validation",
        ).render_as_string(hide_password=False),
        "CARDBI_LOCAL_WORKER_DSN": URL.create(
            "mysql+pymysql",
            username="cardbi_local_worker",
            password=SYNTHETIC_CREDENTIAL,
            host="127.0.0.1",
            port=3307,
            database="cardbi_local_validation",
        ).render_as_string(hide_password=False),
        "CARDBI_LOCAL_EXECUTABLE": str(root / "bin" / "synthetic.exe"),
        "CARDBI_LOCAL_EXECUTABLE_SHA256": "a" * 64,
        "CARDBI_LOCAL_CAPABILITY_PROFILE": str(root / "bin" / "capability.json"),
        "CARDBI_LOCAL_CAPABILITY_SHA256": "b" * 64,
        "CARDBI_LOCAL_PROFILE_ROOT": str(root / "home"),
        "CARDBI_LOCAL_STORAGE_ROOT": str(root / "storage"),
        "CARDBI_LOCAL_BINDING_GENERATION": "synthetic-generation-1",
    }


def test_settings_load_only_local_process_environment(tmp_path: Path, monkeypatch) -> None:
    env = environment(tmp_path)
    monkeypatch.setattr("os.environ", env)
    settings = LocalSettings.from_env()
    assert settings.policy.account_key == "cardbi-v220"
    assert (settings.policy.listen_host, settings.policy.listen_port) == ("127.0.0.1", 8091)
    assert settings.policy.timeout_seconds == 1800
    assert settings.evidence_root == tmp_path / "storage" / "evidence"
    assert settings.backup_root == tmp_path / "storage" / "backups"
    assert "synthetic@" not in repr(settings)
    assert str(tmp_path) not in repr(settings)


@pytest.mark.parametrize("field", list(environment(Path("D:/synthetic"))))
def test_required_fields_never_fall_back(tmp_path: Path, field: str) -> None:
    env = environment(tmp_path)
    del env[field]
    with pytest.raises(LocalSettingsError):
        LocalSettings.from_env(env)


@pytest.mark.parametrize(
    "key,value",
    [
        ("LISTEN_HOST", "0.0.0.0"),
        ("LISTEN_HOST", "localhost"),
        ("LISTEN_PORT", "8092"),
        ("ACCOUNT_KEY", "default"),
        ("ACCOUNT_KEY", "cardbi-v220"),
        ("SOURCE_CONCURRENCY", "2"),
        ("MODE", "managed"),
        ("FORMAL_ENABLED", "true"),
        ("SOURCE_TIMEOUT_SECONDS", "59"),
        ("SOURCE_TIMEOUT_SECONDS", "3601"),
        ("SOURCE_TIMEOUT_SECONDS", "1.5"),
        ("PROFILE_MODE", "unknown"),
        ("EXECUTABLE_SHA256", "not-a-digest"),
        ("BINDING_GENERATION", "../unsafe"),
        ("PROFILE_ROOT", "relative/home"),
        ("STORAGE_ROOT", "relative/storage"),
        ("PROFILE_ROOT", "\\\\synthetic-server\\share\\home"),
    ],
)
def test_unsafe_configuration_is_sanitized(tmp_path: Path, key: str, value: str) -> None:
    env = environment(tmp_path)
    env["CARDBI_LOCAL_" + key] = value
    with pytest.raises(LocalSettingsError) as error:
        LocalSettings.from_env(env)
    assert str(error.value) == "LOCAL_SETTINGS_INVALID"
    assert value not in repr(error.value) or value == "unknown"


@pytest.mark.parametrize("timeout", [60, 3600])
def test_admin_timeout_accepts_inclusive_bounds(tmp_path: Path, timeout: int) -> None:
    env = environment(tmp_path)
    env["CARDBI_LOCAL_SOURCE_TIMEOUT_SECONDS"] = str(timeout)
    assert LocalSettings.from_env(env).policy.timeout_seconds == timeout


@pytest.mark.parametrize("suffix", ["cardbi_dev", "cardbi_test", "mysql", "cardbi_production"])
def test_formal_and_test_databases_are_rejected(tmp_path: Path, suffix: str) -> None:
    env = environment(tmp_path)
    env["CARDBI_LOCAL_WORKER_DSN"] = env["CARDBI_LOCAL_WORKER_DSN"].replace(
        "cardbi_local_validation", suffix
    )
    with pytest.raises(LocalSettingsError):
        LocalSettings.from_env(env)


@pytest.mark.parametrize(
    "dsn",
    [
        URL.create(
            "mysql+pymysql",
            username="root",
            password=SYNTHETIC_CREDENTIAL_2,
            host="127.0.0.1",
            port=3307,
            database="cardbi_local_validation",
        ).render_as_string(hide_password=False),
        URL.create(
            "mysql+pymysql",
            username="cardbi_local_worker",
            password=SYNTHETIC_CREDENTIAL_2,
            host="127.0.0.1",
            port=None,
            database="cardbi_local_validation",
        ).render_as_string(hide_password=False),
        URL.create(
            "mysql+pymysql",
            username="cardbi_local_worker",
            password=SYNTHETIC_CREDENTIAL_2,
            host="remote.invalid",
            port=3307,
            database="cardbi_local_validation",
        ).render_as_string(hide_password=False),
        URL.create(
            "mysql+pymysql",
            username="cardbi_local_worker",
            password=SYNTHETIC_CREDENTIAL_2,
            host="127.0.0.1",
            port=3307,
            database="cardbi_local_validation",
            query={"unix_socket": "/unsafe"},
        ).render_as_string(hide_password=False),
        URL.create(
            "mysql+pymysql",
            username="cardbi_local_read",
            password=SYNTHETIC_CREDENTIAL_2,
            host="127.0.0.1",
            port=3307,
            database="cardbi_local_validation",
        ).render_as_string(hide_password=False),
        "sqlite:///private.db",
    ],
)
def test_dsn_role_transport_and_endpoint_are_explicit(tmp_path: Path, dsn: str) -> None:
    env = environment(tmp_path)
    env["CARDBI_LOCAL_WORKER_DSN"] = dsn
    with pytest.raises(LocalSettingsError) as error:
        LocalSettings.from_env(env)
    assert "private" not in str(error.value)
    assert "mysql" not in repr(error.value)


def test_constructor_revalidates_and_profile_and_storage_cannot_overlap(tmp_path: Path) -> None:
    settings = LocalSettings.from_env(environment(tmp_path))
    for kwargs in (
        {"storage_root": settings.profile_root},
        {"profile_root": settings.evidence_root},
        {"executable": settings.profile_root / ".smartbiaic" / "config.json"},
        {"capability_profile_path": settings.profile_root / ".smartbiaic" / "config.json"},
        {"executable": settings.report_root / "synthetic.exe"},
        {"capability_profile_path": settings.executable},
    ):
        with pytest.raises(LocalSettingsError):
            replace(settings, **kwargs)


def test_local_database_endpoints_must_match(tmp_path: Path) -> None:
    env = environment(tmp_path)
    env["CARDBI_LOCAL_READ_DSN"] = env["CARDBI_LOCAL_READ_DSN"].replace(":3307/", ":3308/")
    with pytest.raises(LocalSettingsError):
        LocalSettings.from_env(env)


def test_web_settings_load_without_worker_or_source_configuration(tmp_path: Path) -> None:
    from cardbi.local_validation import settings as module

    env = environment(tmp_path)
    web_env = {
        key: value for key, value in env.items() if key.endswith(("CONTROL_DSN", "READ_DSN"))
    }
    web = module.LocalWebSettings.from_env(web_env)
    assert web.control_dsn == web_env["CARDBI_LOCAL_CONTROL_DSN"]
    assert web.read_dsn == web_env["CARDBI_LOCAL_READ_DSN"]
    assert not hasattr(web, "worker_dsn") and not hasattr(web, "profile_root")
    assert not hasattr(web, "executable") and not hasattr(web, "storage_root")
    assert "synthetic@" not in repr(web)
    with pytest.raises(LocalSettingsError):
        replace(web, control_dsn=env["CARDBI_LOCAL_WORKER_DSN"])
    with pytest.raises(LocalSettingsError):
        replace(web, read_dsn=web.read_dsn.replace(":3307/", ":3308/"))


@pytest.mark.parametrize("field", ["control_dsn", "read_dsn"])
@pytest.mark.parametrize("change", ["remote", "query", "password", "database"])
def test_web_settings_preserve_closed_dsn_validation(
    tmp_path: Path, field: str, change: str
) -> None:
    from cardbi.local_validation import settings as module

    env = environment(tmp_path)
    web = module.LocalWebSettings(env["CARDBI_LOCAL_CONTROL_DSN"], env["CARDBI_LOCAL_READ_DSN"])
    value = getattr(web, field)
    value = {
        "remote": value.replace("127.0.0.1", "192.0.2.1"),
        "query": value + "?unix_socket=/synthetic",
        "password": value.replace(":synthetic@", ":@"),
        "database": value.replace("cardbi_local_validation", "cardbi_production"),
    }[change]
    with pytest.raises(LocalSettingsError, match="^LOCAL_SETTINGS_INVALID$"):
        replace(web, **{field: value})


def test_report_read_settings_have_only_aggregate_paths_and_policy(tmp_path: Path) -> None:
    from cardbi.local_validation import settings as module

    root = tmp_path / "aggregate"
    read = module.LocalReportReadSettings(root, root / "reports")
    assert read.report_root == root / "reports"
    assert not hasattr(read, "worker_dsn") and not hasattr(read, "profile_root")
    assert not hasattr(read, "evidence_root") and not hasattr(read, "temp_root")
    assert str(root) not in repr(read)
    loaded = module.LocalReportReadSettings.from_env({"CARDBI_LOCAL_STORAGE_ROOT": str(root)})
    assert loaded == read
    for invalid in (root, root / "evidence", tmp_path / "elsewhere", Path("relative")):
        with pytest.raises(LocalSettingsError):
            replace(read, report_root=invalid)
    with pytest.raises(LocalSettingsError):
        replace(read, storage_root=Path("relative"))


def test_narrow_loaders_never_read_worker_fields_from_shared_environment(tmp_path: Path) -> None:
    from cardbi.local_validation import settings as module

    class GuardedEnvironment(dict[str, str]):
        def __getitem__(self, key: str) -> str:
            assert key in {
                "CARDBI_LOCAL_CONTROL_DSN",
                "CARDBI_LOCAL_READ_DSN",
                "CARDBI_LOCAL_STORAGE_ROOT",
            }
            return super().__getitem__(key)

    env = GuardedEnvironment(environment(tmp_path))
    assert module.LocalWebSettings.from_env(env).policy.timeout_seconds == 1800
    assert (
        module.LocalReportReadSettings.from_env(env).report_root == tmp_path / "storage" / "reports"
    )
    for cls in (module.LocalWebSettings, module.LocalReportReadSettings):
        with pytest.raises(LocalSettingsError):
            cls.from_env({**env, "CARDBI_LOCAL_UNRECOGNIZED": "synthetic"})
