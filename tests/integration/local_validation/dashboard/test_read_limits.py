"""Collect-only serving limits; explicit controller capability, no setup fallback."""

import pytest
from sqlalchemy import event

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.dashboard import read_limits
from tests.integration.local_validation.dashboard.test_dataset_publication import PublicationCase


READ_LIMIT_CASE: pytest.StashKey[PublicationCase] = pytest.StashKey()


@pytest.fixture
def limit_case(request):
    case = request.config.stash.get(READ_LIMIT_CASE, None)
    if type(case) is not PublicationCase:
        pytest.skip("UNRUN: explicit synthetic native publication capability required")
    engines = (case.control, case.reader, case.worker)
    expected = tuple("cardbi_dashboard_" + r + "_test" for r in ("control", "read", "worker"))
    if tuple(e.url.username for e in engines) != expected or case.temporary_accounts != frozenset(
        expected
    ):
        raise RuntimeError("EXACT_THREE_NEW_ROLES_REQUIRED")
    for engine in engines:
        if (engine.url.host, engine.url.port, engine.url.database) != (
            "127.0.0.1",
            3307,
            "cardbi_test",
        ):
            raise RuntimeError("EXACT_NATIVE_TEST_ENDPOINT_REQUIRED")
        with engine.connect() as connection:
            current, database, version = connection.exec_driver_sql(
                "SELECT CURRENT_USER(), DATABASE(), VERSION()"
            ).one()
            if (
                current.partition("@")[0] != engine.url.username
                or database != "cardbi_test"
                or not version.startswith("8.4.")
                or connection.get_isolation_level() != "READ COMMITTED"
            ):
                raise RuntimeError("NATIVE_IDENTITY_ISOLATION_REQUIRED")
    assert case.dataset.members, "controller must prepare genuine nonempty synthetic inputs"
    return case


def test_native_supported_historical_reads_have_only_bounded_selects(limit_case):
    case = limit_case
    receipt = case.writer().publish(case.dataset, case.context.expected_generation)
    queries = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        query = context.compiled.statement
        assert query.is_select and query._limit_clause is not None
        queries.append(query._limit_clause.value)

    event.listen(case.reader, "before_cursor_execute", observe)
    try:
        with case.reads().hold(receipt.snapshot_id, case.context.actor) as dataset:
            assert dataset == case.dataset and dataset.dataset_sha256 == case.dataset.dataset_sha256
    finally:
        event.remove(case.reader, "before_cursor_execute", observe)
    assert queries and max(queries) <= max(2_000_001, 100_001)


def test_native_writer_veto_precedes_any_sql_or_native_hold(limit_case, monkeypatch):
    case = limit_case
    monkeypatch.setattr(read_limits, "MEMBERS", len(case.dataset.members) - 1)
    monkeypatch.setattr(case.inputs, "hold", lambda *_: pytest.fail("native hold on resource veto"))

    def forbidden(*_):
        pytest.fail("SQL on resource veto")

    event.listen(case.worker, "before_cursor_execute", forbidden)
    try:
        with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
            case.writer().publish(case.dataset, case.context.expected_generation)
    finally:
        event.remove(case.worker, "before_cursor_execute", forbidden)
