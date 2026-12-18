from pathlib import Path

import pytest

from cardbi.config.settings import RawIngestionSettings, SettingsError


def test_settings_load_absolute_distinct_directories(monkeypatch, tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    archive = tmp_path / "archive"
    monkeypatch.setenv("CARDBI_RAW_INBOX", str(inbox))
    monkeypatch.setenv("CARDBI_RAW_ARCHIVE", str(archive))
    monkeypatch.setenv("CARDBI_RAW_CONTRACT_VERSION", "1")
    monkeypatch.setenv("CARDBI_MAX_PACKAGE_BYTES", "1048576")

    settings = RawIngestionSettings.from_env()

    assert settings.raw_inbox == inbox.resolve()
    assert settings.raw_archive == archive.resolve()
    assert settings.contract_version == 1
    assert settings.max_package_bytes == 1_048_576


def test_settings_reject_same_inbox_and_archive(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CARDBI_RAW_INBOX", str(tmp_path))
    monkeypatch.setenv("CARDBI_RAW_ARCHIVE", str(tmp_path))
    monkeypatch.setenv("CARDBI_RAW_CONTRACT_VERSION", "1")
    monkeypatch.setenv("CARDBI_MAX_PACKAGE_BYTES", "1048576")

    with pytest.raises(SettingsError, match="must be different"):
        RawIngestionSettings.from_env()


def test_settings_reject_relative_raw_directory(monkeypatch) -> None:
    monkeypatch.setenv("CARDBI_RAW_INBOX", "relative/inbox")
    monkeypatch.setenv("CARDBI_RAW_ARCHIVE", "relative/archive")
    monkeypatch.setenv("CARDBI_RAW_CONTRACT_VERSION", "1")
    monkeypatch.setenv("CARDBI_MAX_PACKAGE_BYTES", "1048576")

    with pytest.raises(SettingsError, match="absolute"):
        RawIngestionSettings.from_env()
