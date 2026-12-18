"""Synthetic health capability tests: no CLI, profiles, network or services."""

from dataclasses import replace
from datetime import timedelta
import importlib
import importlib.util
from types import SimpleNamespace

import pytest

from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.control_contracts import local_control_policy_sha256
from cardbi.local_validation.contracts import LocalPolicy
from tests.helpers.local_validation import NOW, principal


def modules():
    assert importlib.util.find_spec("cardbi.local_validation.dashboard.health"), (
        "worker health capability missing"
    )
    return (
        importlib.import_module("cardbi.local_validation.dashboard.health"),
        importlib.import_module("cardbi.local_validation.dashboard.collection_contracts"),
    )


def binding():
    _, c = modules()
    return c.HealthBinding(
        "synthetic-worker",
        "binding-1",
        "a" * 64,
        "b" * 64,
        "c" * 64,
        "d" * 64,
        "e" * 64,
        local_control_policy_sha256(LocalPolicy()),
        principal().institution_ids,
    )


def health_case():
    h, c = modules()
    bound = binding()
    proof = c.VerifiedBinding(bound, NOW)
    provider = SimpleNamespace(current=lambda: proof)
    row = c.HealthRecord(bound, NOW, NOW, NOW + timedelta(seconds=15), True, None)
    reader = SimpleNamespace(get=lambda identity: row, get_tx=lambda connection, identity: row)
    return h.WorkerHealth(reader, provider), bound, row, reader, provider


@pytest.mark.parametrize(
    "change", ["missing", "false", "stale", "future", "binding", "authority-absent", "scope"]
)
def test_health_fails_closed_without_fresh_exact_attestation(change):
    health, bound, row, reader, provider = health_case()
    actor = principal()
    if change == "missing":
        reader.get = lambda identity: None
    elif change == "false":
        reader.get = lambda identity: replace(
            row,
            ready=False,
            safe_error=__import__(
                "cardbi.local_validation.contracts", fromlist=["LocalErrorCode"]
            ).LocalErrorCode.SOURCE_INCOMPLETE,
        )
    elif change == "stale":
        row = replace(
            row,
            heartbeat_at=NOW - timedelta(seconds=16),
            verified_at=NOW - timedelta(seconds=16),
            expires_at=NOW - timedelta(seconds=1),
        )
        reader.get = lambda identity: row
    elif change == "future":
        row = replace(
            row, heartbeat_at=NOW + timedelta(seconds=1), expires_at=NOW + timedelta(seconds=15)
        )
        reader.get = lambda identity: row
    elif change == "binding":
        provider.current = lambda: modules()[1].VerifiedBinding(
            replace(bound, schema_sha256="f" * 64), NOW
        )
    elif change == "authority-absent":
        provider.current = lambda: None
    else:
        actor = replace(actor, institution_ids=("unauthorized",))
    with pytest.raises(LocalRepositoryError):
        health.attest(actor, NOW)
    assert health.ready(actor, NOW) is False


def test_health_read_is_zero_source_and_public_reader_cannot_publish():
    health, bound, row, _, _ = health_case()
    assert health.attest(principal(), NOW) == row
    assert health.ready(principal(), NOW) is True
    assert health.ready_tx(object(), principal(), NOW) == row
    assert not hasattr(health, "publish") and not hasattr(health, "heartbeat")


def test_publisher_uses_only_injected_precheck_and_preserves_generation():
    h, c = modules()
    bound = binding()
    rows = []
    publisher = h.WorkerHealthPublisher(
        SimpleNamespace(write=lambda row: rows.append(row)),
        SimpleNamespace(current=lambda: c.VerifiedBinding(bound, NOW)),
    )
    publisher.heartbeat(NOW)
    publisher.heartbeat(NOW + timedelta(seconds=5))
    assert rows[0].binding == rows[1].binding == bound
    assert rows[1].expires_at == NOW + timedelta(seconds=20)


def test_health_lock_delay_uses_time_after_lock_not_precheck():
    health, _, row, reader, _ = health_case()
    clock = [NOW]

    def delayed(connection, identity):
        clock[0] = NOW + timedelta(seconds=16)
        return row

    reader.get_tx = delayed
    with pytest.raises(LocalRepositoryError):
        health.locked_ready(object(), principal(), lambda connection: clock[0])


def test_public_health_ready_is_boolean_and_absence_is_false():
    health, _, _, _, provider = health_case()
    assert health.ready(principal(), NOW) is True
    provider.current = lambda: None
    assert health.ready(principal(), NOW) is False
