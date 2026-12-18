"""Deferred MySQL 8.4 historical read tests; dedicated cardbi_test only, serial."""

from datetime import UTC, date, datetime
from collections.abc import Generator

import pytest
from sqlalchemy import Engine, create_engine, delete, event, update
from sqlalchemy.pool import NullPool

# Reuse only the fail-closed test identity/cleanup fixtures, not production identities.
from tests.integration.mysql.conftest import (  # noqa: F401
    clean_schema,
    mysql_admin_connection,
    mysql_test_url,
)
from tests.integration.mysql.test_input_commit import _committable_command
from tests.helpers.report_snapshots import manifest
from cardbi.contracts.report_input import InputSelection, SnapshotContractError
from cardbi.config.database import DatabaseRole
from cardbi.persistence.repository import MySqlInputCommitRepository
from cardbi.persistence.schema import metadata
from cardbi.warehouse.dwd import build_dwd
from cardbi.warehouse.input_repository import MySqlFixedInputReader

pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def mysql_engine() -> Generator[Engine]:
    # Verify the endpoint BEFORE connection or cleanup, not just before CREATE TABLE.
    url = mysql_test_url(DatabaseRole.TEST)
    if url.database != "cardbi_test" or url.host != "127.0.0.1" or url.port != 3307:
        raise RuntimeError("fixed-input tests require dedicated cardbi_test on port 3307")
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            if connection.exec_driver_sql("SELECT CURRENT_USER()").scalar_one() != "cardbi_test@%":
                raise RuntimeError("fixed-input tests require the isolated test identity")
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def fixed_input_schema(clean_schema, mysql_admin_connection):  # noqa: F811
    url = mysql_admin_connection.engine.url
    if url.database != "cardbi_test" or url.host != "127.0.0.1" or url.port != 3307:
        raise RuntimeError("fixed-input tests require dedicated cardbi_test on port 3307")
    metadata.create_all(mysql_admin_connection)
    mysql_admin_connection.commit()


def commit(engine, command):
    with engine.connect() as connection:
        result = MySqlInputCommitRepository(connection).commit(command)
    assert result.input_version_id is not None
    return InputSelection(
        command.batch_identity,
        result.input_version_id,
        command.run_id,
        command.raw_sha256,
        command.candidate.accepted_content_sha256,
    )


def fixed_manifest(*selections):
    return manifest(tuple(selections), cutoff=datetime(2026, 10, 1, tzinfo=UTC))


def test_old_input_survives_current_pointer_change(mysql_engine: Engine):
    first = _committable_command(date(2026, 9, 1), run_id="historical-a")
    chosen = commit(mysql_engine, first)
    reader = MySqlFixedInputReader(mysql_engine)
    fixed = fixed_manifest(chosen)
    before = reader.read(fixed)
    before_dwd = build_dwd(before)
    later = _committable_command(
        date(2026, 9, 2), run_id="historical-b", rows=(("later", "later"),)
    )
    commit(mysql_engine, later)
    with mysql_engine.begin() as connection:
        tables = metadata.tables
        # Remove the old mutable pointer; later B's pointer remains current.
        connection.execute(
            delete(tables["ods_card_order_current"]).where(
                tables["ods_card_order_current"].c.candidate_key_digest
                == bytes.fromhex(first.accepted_versions[0].candidate_key_digest)
            )
        )
        connection.execute(update(tables["ingestion_batch"]).values(status="failed"))
        connection.execute(
            update(tables["ingestion_checkpoint"]).values(
                confirmed_business_date=date(2026, 9, 3), revision=99
            )
        )
    after = reader.read(fixed)
    assert after == before
    assert build_dwd(after) == before_dwd


@pytest.mark.parametrize("tamper", ("member", "accepted", "identity", "attempt", "parser"))
def test_missing_or_tampered_member_is_rejected(mysql_engine: Engine, tamper):
    command = _committable_command(date(2026, 9, 1), run_id="tamper-a")
    chosen = commit(mysql_engine, command)
    tables = metadata.tables
    with mysql_engine.begin() as connection:
        if tamper == "member":
            connection.execute(delete(tables["input_version_member"]))
        elif tamper == "accepted":
            connection.execute(
                update(tables["input_version"]).values(accepted_content_sha256=b"x" * 32)
            )
        elif tamper == "identity":
            connection.execute(
                update(tables["ods_card_order_version"]).values(source_resource_id="wrong")
            )
        elif tamper == "attempt":
            connection.execute(update(tables["ingestion_attempt"]).values(status="failed"))
        else:
            connection.execute(update(tables["input_version"]).values(parser_version="wrong"))
    with pytest.raises(SnapshotContractError):
        MySqlFixedInputReader(mysql_engine).read(fixed_manifest(chosen))


def test_same_version_multiple_members_preserves_lineage(mysql_engine: Engine):
    first = commit(mysql_engine, _committable_command(date(2026, 9, 1), run_id="shared-a"))
    second = commit(mysql_engine, _committable_command(date(2026, 9, 2), run_id="shared-b"))
    result = build_dwd(MySqlFixedInputReader(mysql_engine).read(fixed_manifest(first, second)))
    assert result.unique_fact_count == 1
    assert result.member_count == 2
    assert {link.input_version_id for link in result.facts[0].lineage} == {
        first.input_version_id,
        second.input_version_id,
    }
    assert all(
        link.run_id == first.run_id and link.raw_sha256 == first.raw_sha256
        for link in result.facts[0].lineage
    )


def test_same_candidate_different_versions_across_dates_is_rejected(mysql_engine: Engine):
    first = commit(mysql_engine, _committable_command(date(2026, 9, 1), run_id="version-a"))
    # Separate immutable evidence, with no current pointer influencing selection.
    with mysql_engine.begin() as connection:
        connection.execute(delete(metadata.tables["ods_card_order_current"]))
    second = commit(
        mysql_engine,
        _committable_command(date(2026, 9, 2), run_id="version-b", rows=(("key-1", "different"),)),
    )
    with pytest.raises(SnapshotContractError, match="CONFLICTING_VERSION"):
        MySqlFixedInputReader(mysql_engine).read(fixed_manifest(first, second))


def test_successful_zero_row_input_is_readable(mysql_engine: Engine):
    chosen = commit(mysql_engine, _committable_command(date(2026, 9, 1), run_id="zero-a", rows=()))
    result = MySqlFixedInputReader(mysql_engine).read(fixed_manifest(chosen))
    assert result.rows == ()
    assert result.evidence[0].complete
    assert result.evidence[0].raw_count == 0


@pytest.mark.parametrize("field", ("run_id", "raw_sha256", "accepted_content_sha256"))
def test_manifest_must_bind_exact_selected_input_identity(mysql_engine: Engine, field):
    from dataclasses import replace

    chosen = commit(mysql_engine, _committable_command(date(2026, 9, 1), run_id="identity-a"))
    wrong = "wrong-run" if field == "run_id" else "1" * 64
    chosen = replace(chosen, **{field: wrong})
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        MySqlFixedInputReader(mysql_engine).read(fixed_manifest(chosen))


def test_selected_replay_requires_original_committed_observation(mysql_engine: Engine):
    first = commit(mysql_engine, _committable_command(date(2026, 9, 1), run_id="origin-a"))
    second = commit(mysql_engine, _committable_command(date(2026, 9, 2), run_id="origin-b"))
    with mysql_engine.begin() as connection:
        attempt = metadata.tables["ingestion_attempt"]
        connection.execute(
            update(attempt).where(attempt.c.run_id == first.run_id).values(status="failed")
        )
    with pytest.raises(SnapshotContractError):
        MySqlFixedInputReader(mysql_engine).read(fixed_manifest(second))


def test_reader_emits_only_selects_and_uses_fixed_keyset_pages(mysql_engine: Engine, monkeypatch):
    chosen = commit(
        mysql_engine,
        _committable_command(
            date(2026, 9, 1),
            run_id="paged-a",
            rows=tuple((f"key-{i}", f"content-{i}") for i in range(5)),
        ),
    )
    import cardbi.warehouse.input_repository as module

    monkeypatch.setattr(module, "_PAGE_SIZE", 2)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(mysql_engine, "before_cursor_execute", capture)
    try:
        result = MySqlFixedInputReader(mysql_engine).read(fixed_manifest(chosen))
    finally:
        event.remove(mysql_engine, "before_cursor_execute", capture)
    assert len(result.rows) == 5
    assert [row.record.row_version_id for row in result.rows] == sorted(
        row.record.row_version_id for row in result.rows
    )
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    assert not any(
        name in sql.lower()
        for sql in statements
        for name in ("ods_card_order_current", "ingestion_checkpoint", "smartbi_extraction", "p0_")
    )
