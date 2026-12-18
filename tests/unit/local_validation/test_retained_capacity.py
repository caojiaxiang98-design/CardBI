import pytest

from cardbi.local_validation import storage
from tests.unit.local_validation.test_storage import synthetic_settings, safe_facts, abundant_space


def test_retained_report_admission_has_no_source_output_or_unbounded_credit(tmp_path):
    settings = synthetic_settings(tmp_path)
    with storage.reserve_local_retained_capacity(settings, reserve_bytes=10,
            acl_reader=safe_facts, free_bytes=abundant_space) as capacity:
        capacity.before_write(6)
        capacity.before_write(4)
        with pytest.raises(storage.LocalStorageError):
            capacity.before_write(1)
    with pytest.raises(storage.LocalStorageError):
        capacity.before_write(0)
