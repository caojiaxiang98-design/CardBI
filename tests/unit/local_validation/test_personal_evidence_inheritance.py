"""Personal-only evidence inheritance; no source or database calls."""

from dataclasses import replace

import pytest

from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.local_validation.local_source_artifacts import LocalSourceArtifactStore
from cardbi.local_validation.storage import LocalStorageError
from tests.unit.local_validation.test_storage import synthetic_settings, safe_facts


def test_personal_evidence_accepts_inherited_acl(tmp_path):
    settings = synthetic_settings(tmp_path)
    store = LocalSourceArtifactStore(settings, acl_reader=safe_facts)
    assert store._evidence_acl().protected is False


def test_managed_evidence_still_requires_protected_acl(tmp_path):
    settings = replace(
        synthetic_settings(tmp_path), profile_mode=SmartBiProfileMode.MANAGED_SERVICE
    )
    store = LocalSourceArtifactStore(settings, acl_reader=safe_facts)
    with pytest.raises(LocalStorageError):
        store._evidence_acl()
