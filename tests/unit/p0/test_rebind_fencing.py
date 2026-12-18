"""Offline wrapper boundary: operator may CALL, but never SELECT intent tables."""

from contextlib import contextmanager
from dataclasses import fields, replace
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pymysql
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.repository import P0CampaignRepository
from tests.unit.p0.test_coordinator import _intent


@pytest.mark.parametrize("lost_commit", [False, True])
def test_operator_rebind_rotates_launch_token_and_recovers_only_through_procedure(
    monkeypatch, lost_commit
):
    manifest = build_round3_manifest()
    now = datetime(2026, 10, 16, tzinfo=timezone.utc)
    old = _intent(manifest, 1)
    rebound = replace(old, intent_token="b" * 64, created_at_utc=now)
    row = {f.name: getattr(rebound, f.name) for f in fields(rebound) if f.name != "managed_binding"}
    row.update(attestation_version=2, **rebound.managed_binding.mapping())
    statements = []
    connection = MagicMock()

    def execute(statement, parameters):
        sql = str(statement)
        statements.append((sql, parameters))
        if not sql.startswith("CALL "):
            raise PermissionError("operator has no intent table SELECT")
        result = MagicMock()
        result.mappings.return_value.one_or_none.return_value = row
        return result

    connection.execute.side_effect = execute

    @contextmanager
    def opened():
        yield connection

    @contextmanager
    def transaction():
        yield connection
        if lost_commit:
            raise OperationalError(
                "commit", None, pymysql.err.OperationalError(2013, "synthetic disconnect")
            )

    engine = create_engine("mysql+pymysql" + "://synthetic@127.0.0.1:3307/cardbi_test")
    monkeypatch.setattr(engine, "begin", transaction)
    monkeypatch.setattr(engine, "connect", opened)
    repository = P0CampaignRepository(engine, clock=lambda: now, token_factory=lambda: "b" * 64)
    result = repository.rebind_intent(
        manifest.campaign_id,
        manifest.manifest_sha256,
        intent_token=old.intent_token,
        cli_artifact_sha256=old.cli_artifact_sha256,
        cli_version=old.cli_version,
        managed_binding=old.managed_binding,
    )
    assert result == rebound
    assert result.intent_token != old.intent_token
    assert any(sql.startswith("CALL inspect_p0_rebound_intent") for sql, _ in statements)
    assert statements[0][1]["new_token"] == rebound.intent_token
