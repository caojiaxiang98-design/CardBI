from dataclasses import replace
import pytest
from cardbi.connector.smartbi.profile import AclOwnership
from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.local_validation.storage import LocalStorageError
from cardbi.local_validation.dashboard.qualification_validation import _CapturedSource
from tests.unit.local_validation.test_storage import synthetic_settings, safe_facts


def test_captured_source_accepts_personal_system_home_and_rechecks_owner(tmp_path):
    settings = synthetic_settings(tmp_path)
    changed = False

    def reader(path):
        value = safe_facts(path)
        if path == settings.profile_root:
            return replace(
                value,
                owner_is_current=False,
                ownership=AclOwnership.TRUSTED_SYSTEM if not changed else AclOwnership.CURRENT,
            )
        return value

    captured = _CapturedSource(settings, reader)
    assert captured.current()
    changed = True
    assert not captured.current()


def test_captured_source_managed_home_still_rejects_system_owner(tmp_path):
    settings = replace(
        synthetic_settings(tmp_path), profile_mode=SmartBiProfileMode.MANAGED_SERVICE
    )

    def reader(path):
        value = replace(safe_facts(path), protected=True)
        return (
            replace(value, owner_is_current=False, ownership=AclOwnership.TRUSTED_SYSTEM)
            if path == settings.profile_root
            else value
        )

    with pytest.raises(LocalStorageError):
        _CapturedSource(settings, reader)
