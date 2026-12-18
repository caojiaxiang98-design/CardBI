"""Pure safeguards for synthetic integration teardown, with no SQL authority."""

from threading import Event, Thread

import pytest

from tests.integration.local_validation.conftest import assert_local_test_workers_stopped


def test_live_owned_worker_refuses_cleanup_before_any_sql():
    release = Event()
    thread = Thread(target=release.wait, name="cardbi-local-fixture-guard", daemon=True)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="LOCAL_TEST_WORKER_ACTIVE_EVIDENCE_RETAINED"):
            assert_local_test_workers_stopped()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()
    assert_local_test_workers_stopped()


def test_unrelated_thread_does_not_grant_or_block_owned_cleanup():
    release = Event()
    thread = Thread(target=release.wait, name="synthetic-unrelated-thread", daemon=True)
    thread.start()
    try:
        assert_local_test_workers_stopped()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()
