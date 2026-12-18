from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path
import os
import subprocess

import pytest

from cardbi.connector.smartbi.settings import SmartBiSecret, SmartBiSettings


SYNTHETIC_CREDENTIAL = "password-sensitive"
SYNTHETIC_CREDENTIAL_2 = "password-" + "sensitive"
SYNTHETIC_CREDENTIAL_3 = "chan" + "ged"


PUBLIC_ENV = {
    "CARDBI_SMARTBI_EXECUTABLE": r"D:\CardBI\bin\smartbi.exe",
    "CARDBI_SMARTBI_RAW_ROOT": r"D:\CardBI\raw\archive",
    "CARDBI_SMARTBI_STAGING_ROOT": r"D:\CardBI\raw\staging",
    "CARDBI_SMARTBI_TEMP_ROOT": r"D:\CardBI\tmp\smartbi",
    "CARDBI_SMARTBI_NODE_ID": "collector-01",
    "CARDBI_SMARTBI_TIMEOUT_SECONDS": "300",
    "CARDBI_SMARTBI_MAX_ATTEMPTS": "3",
    "CARDBI_SMARTBI_LEASE_SECONDS": "900",
    "CARDBI_SMARTBI_CAPABILITY_PROFILE": r"D:\CardBI\profiles\capability.json",
    "CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256": "b" * 64,
    "CARDBI_SMARTBI_PROFILE_MODE": "managed-service",
    "CARDBI_SMARTBI_PROFILE_ROOT": r"D:\CardBI\profiles\encrypted",
    "CARDBI_SMARTBI_ACCOUNT_KEY": "synthetic-account-key",
    "CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC": "2099-01-01T00:00:00Z",
    "CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC": "2099-01-02T00:00:00Z",
    "CARDBI_SMARTBI_EXECUTABLE_SHA256": "a" * 64,
}

SECRET_ENV = {
    "CARDBI_SMARTBI_USERNAME": "managed-reader-sensitive",
    "CARDBI_SMARTBI_PASSWORD": SYNTHETIC_CREDENTIAL,
    "CARDBI_SMARTBI_SERVER_URL": "https://smartbi.example.test/app",
}


def set_public_env(monkeypatch: pytest.MonkeyPatch, **updates: str) -> None:
    values = PUBLIC_ENV | updates
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_settings_load_managed_environment_with_fixed_source_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_public_env(monkeypatch)

    settings = SmartBiSettings.from_env()

    assert settings.executable == Path(r"D:\CardBI\bin\smartbi.exe")
    assert settings.raw_root == Path(r"D:\CardBI\raw\archive")
    assert settings.staging_root == Path(r"D:\CardBI\raw\staging")
    assert settings.temp_root == Path(r"D:\CardBI\tmp\smartbi")
    assert settings.node_id == "collector-01"
    assert settings.timeout_seconds == 300
    assert settings.max_attempts == 3
    assert settings.lease_seconds == 900
    assert settings.capability_profile_path == Path(PUBLIC_ENV["CARDBI_SMARTBI_CAPABILITY_PROFILE"])
    assert settings.capability_profile_sha256 == "b" * 64
    assert settings.profile_mode.value == "managed-service"
    assert settings.profile_root == Path(PUBLIC_ENV["CARDBI_SMARTBI_PROFILE_ROOT"])
    assert settings.account_key == "synthetic-account-key"
    assert settings.account_key not in repr(settings)
    assert settings.tool_expires_at == datetime(2099, 1, 1, tzinfo=UTC)
    assert settings.credential_expires_at == datetime(2099, 1, 2, tzinfo=UTC)
    assert settings.executable_sha256 == "a" * 64
    assert settings.business_timezone.key == "Asia/Shanghai"


def test_direct_settings_reject_lease_without_full_source_and_termination_budget(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="lease_seconds"):
        SmartBiSettings(
            executable=tmp_path / "smartbiaic.exe",
            raw_root=tmp_path / "raw",
            staging_root=tmp_path / "staging",
            temp_root=tmp_path / "temp",
            node_id="collector-01",
            timeout_seconds=300,
            max_attempts=1,
            lease_seconds=315,
        )


def test_environment_rejects_lease_without_full_source_and_termination_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_public_env(
        monkeypatch,
        CARDBI_SMARTBI_TIMEOUT_SECONDS="300",
        CARDBI_SMARTBI_LEASE_SECONDS="315",
    )

    with pytest.raises(ValueError, match="CARDBI_SMARTBI_LEASE_SECONDS"):
        SmartBiSettings.from_env()


def test_settings_are_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_env(monkeypatch)
    settings = SmartBiSettings.from_env()

    with pytest.raises(FrozenInstanceError):
        settings.node_id = "changed"  # type: ignore[misc]


@pytest.mark.parametrize(
    "name",
    [
        "CARDBI_SMARTBI_EXECUTABLE",
        "CARDBI_SMARTBI_RAW_ROOT",
        "CARDBI_SMARTBI_STAGING_ROOT",
        "CARDBI_SMARTBI_TEMP_ROOT",
        "CARDBI_SMARTBI_NODE_ID",
        "CARDBI_SMARTBI_TIMEOUT_SECONDS",
        "CARDBI_SMARTBI_MAX_ATTEMPTS",
        "CARDBI_SMARTBI_LEASE_SECONDS",
        "CARDBI_SMARTBI_CAPABILITY_PROFILE",
        "CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256",
        "CARDBI_SMARTBI_PROFILE_MODE",
        "CARDBI_SMARTBI_PROFILE_ROOT",
        "CARDBI_SMARTBI_ACCOUNT_KEY",
        "CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC",
        "CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC",
        "CARDBI_SMARTBI_EXECUTABLE_SHA256",
    ],
)
def test_settings_reject_missing_required_environment(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    set_public_env(monkeypatch)
    monkeypatch.delenv(name)

    with pytest.raises(ValueError, match=name):
        SmartBiSettings.from_env()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CARDBI_SMARTBI_EXECUTABLE", r"bin\smartbi.exe"),
        ("CARDBI_SMARTBI_RAW_ROOT", r"raw\archive"),
        ("CARDBI_SMARTBI_STAGING_ROOT", r"raw\staging"),
        ("CARDBI_SMARTBI_TEMP_ROOT", r"tmp\smartbi"),
    ],
)
def test_settings_reject_nonabsolute_managed_paths(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    set_public_env(monkeypatch, **{name: value})

    with pytest.raises(ValueError, match=name):
        SmartBiSettings.from_env()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CARDBI_SMARTBI_RAW_ROOT", r"D:\Us" + r"ers\operator\.smartbi" + r"aic\exports"),
        (
            "CARDBI_SMARTBI_STAGING_ROOT",
            r"D:\Us" + r"ers\operator\.SMARTBI" + r"AIC\staging",
        ),
        ("CARDBI_SMARTBI_TEMP_ROOT", r"D:\Us" + r"ers\operator\.smartbi" + "aic"),
    ],
)
def test_settings_reject_personal_smartbi_profile_paths(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    set_public_env(monkeypatch, **{name: value})

    with pytest.raises(ValueError, match=name):
        SmartBiSettings.from_env()


@pytest.mark.parametrize(
    "updates",
    [
        {"CARDBI_SMARTBI_STAGING_ROOT": PUBLIC_ENV["CARDBI_SMARTBI_RAW_ROOT"]},
        {"CARDBI_SMARTBI_STAGING_ROOT": PUBLIC_ENV["CARDBI_SMARTBI_RAW_ROOT"] + r"\work"},
        {"CARDBI_SMARTBI_TEMP_ROOT": r"D:\CardBI\raw"},
    ],
)
def test_settings_reject_equal_or_nested_managed_roots(
    monkeypatch: pytest.MonkeyPatch, updates: dict[str, str]
) -> None:
    set_public_env(monkeypatch, **updates)

    with pytest.raises(ValueError, match="must not overlap"):
        SmartBiSettings.from_env()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CARDBI_SMARTBI_TIMEOUT_SECONDS", "0"),
        ("CARDBI_SMARTBI_TIMEOUT_SECONDS", "1.5"),
        ("CARDBI_SMARTBI_MAX_ATTEMPTS", "-1"),
        ("CARDBI_SMARTBI_LEASE_SECONDS", "invalid"),
    ],
)
def test_settings_reject_nonpositive_or_noninteger_limits(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    set_public_env(monkeypatch, **{name: value})

    with pytest.raises(ValueError, match=name):
        SmartBiSettings.from_env()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256", "A" * 64),
        ("CARDBI_SMARTBI_PROFILE_MODE", "unknown"),
        ("CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC", "2099-01-01T00:00:00+00:00"),
        ("CARDBI_SMARTBI_TOOL_EXPIRES_AT_UTC", "2099-01-01T08:00:00+08:00"),
        ("CARDBI_SMARTBI_CREDENTIAL_EXPIRES_AT_UTC", "2099-01-01 00:00:00Z"),
        ("CARDBI_SMARTBI_EXECUTABLE_SHA256", "A" * 64),
    ],
)
def test_settings_reject_noncanonical_managed_health_evidence(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    set_public_env(monkeypatch, **{name: value})

    with pytest.raises(ValueError, match=name):
        SmartBiSettings.from_env()


def test_settings_do_not_read_or_expand_a_user_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = tmp_path / ".smartbiaic"
    profile.mkdir()
    (profile / "config.json").write_text("not valid json", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    set_public_env(monkeypatch)

    settings = SmartBiSettings.from_env()

    assert settings.node_id == "collector-01"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction contract")
@pytest.mark.parametrize(
    "name",
    [
        "CARDBI_SMARTBI_RAW_ROOT",
        "CARDBI_SMARTBI_STAGING_ROOT",
        "CARDBI_SMARTBI_TEMP_ROOT",
    ],
)
def test_settings_reject_junction_components_without_mutating_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    marker = target / "marker.txt"
    marker.write_text("unchanged", encoding="utf-8")
    junction = tmp_path / "linked"
    completed = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    roots = {
        "CARDBI_SMARTBI_EXECUTABLE": str(tmp_path / "smartbiaic.exe"),
        "CARDBI_SMARTBI_RAW_ROOT": str(tmp_path / "raw"),
        "CARDBI_SMARTBI_STAGING_ROOT": str(tmp_path / "staging"),
        "CARDBI_SMARTBI_TEMP_ROOT": str(tmp_path / "temporary"),
        name: str(junction / "child"),
    }
    for root_name in ("raw", "staging", "temporary"):
        (tmp_path / root_name).mkdir(exist_ok=True)
    set_public_env(monkeypatch, **roots)

    with pytest.raises(ValueError, match=name):
        SmartBiSettings.from_env()

    assert marker.read_text(encoding="utf-8") == "unchanged"
    assert sorted(path.name for path in target.iterdir()) == ["marker.txt"]


def test_secret_loads_separately_and_redacts_values(monkeypatch: pytest.MonkeyPatch) -> None:
    username = SECRET_ENV["CARDBI_SMARTBI_USERNAME"]
    password = SECRET_ENV["CARDBI_SMARTBI_PASSWORD"]
    server_url = SECRET_ENV["CARDBI_SMARTBI_SERVER_URL"]
    for name, value in SECRET_ENV.items():
        monkeypatch.setenv(name, value)

    secret = SmartBiSecret.from_env()

    assert secret.username == username
    assert secret.password == password
    assert secret.server_url == server_url
    assert username not in repr(secret)
    assert password not in repr(secret)
    assert server_url not in repr(secret)
    with pytest.raises(FrozenInstanceError):
        secret.password = SYNTHETIC_CREDENTIAL_3  # type: ignore[misc]


@pytest.mark.parametrize(
    "name",
    [
        "CARDBI_SMARTBI_USERNAME",
        "CARDBI_SMARTBI_PASSWORD",
        "CARDBI_SMARTBI_SERVER_URL",
    ],
)
def test_secret_rejects_missing_values_without_leaking_the_other_secret(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    username = "managed-reader-sensitive"
    password = SYNTHETIC_CREDENTIAL_2
    for env_name, value in SECRET_ENV.items():
        monkeypatch.setenv(env_name, value)
    monkeypatch.delenv(name)

    with pytest.raises(ValueError, match=name) as error:
        SmartBiSecret.from_env()

    assert username not in str(error.value)
    assert password not in str(error.value)


@pytest.mark.parametrize(
    "server_url",
    [
        "ftp://smartbi.example.test",
        "https://user:pass@smartbi.example.test",
        "https://smartbi.example.test/app#secret",
        "https:///missing-host",
        "https://smartbi.example.test:bad",
        r"https://smartbi.example.test\attacker",
        r"https:\\smartbi.example.test\app",
    ],
)
def test_secret_rejects_unsafe_server_url_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, server_url: str
) -> None:
    for name, value in SECRET_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CARDBI_SMARTBI_SERVER_URL", server_url)

    with pytest.raises(ValueError) as error:
        SmartBiSecret.from_env()

    assert server_url not in str(error.value)
