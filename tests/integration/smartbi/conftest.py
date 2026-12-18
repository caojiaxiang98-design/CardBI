from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import Connection, Engine, create_engine, event, inspect
from sqlalchemy.pool import NullPool

from cardbi.config.database import DatabaseRole
from tests.integration.mysql.conftest import (
    _PRODUCTION_CREATE_DEFINER,
    _drop_round_1b_tables,
    mysql_test_url,
)

from .harness import AdapterHarness


@pytest.fixture(scope="session")
def smartbi_mysql_engine() -> Generator[Engine]:
    engine = create_engine(mysql_test_url(DatabaseRole.TEST), poolclass=NullPool)
    root = Path(__file__).resolve().parents[3]
    config = Config(str(root / "alembic.ini"))
    with engine.connect() as connection:
        identity = connection.exec_driver_sql("SELECT CURRENT_USER()").scalar_one()
        if identity != "cardbi_test@%":
            raise RuntimeError("SmartBI integration requires the CardBI test account")
        _reset_cardbi_schema(connection)
        config.attributes["connection"] = connection
        _upgrade_test_schema(connection, config)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def clean_smartbi_database(request: pytest.FixtureRequest) -> Generator[None]:
    # Local fixture contract tests must never initialize or reset MySQL.
    if request.node.path.stem == "test_fake_cli_contract":
        yield
        return
    smartbi_mysql_engine = request.getfixturevalue("smartbi_mysql_engine")
    _clear_database(smartbi_mysql_engine)
    yield
    _clear_database(smartbi_mysql_engine)


@pytest.fixture
def adapter_harness(tmp_path: Path, smartbi_mysql_engine: Engine) -> AdapterHarness:
    return AdapterHarness(tmp_path, smartbi_mysql_engine)


def _clear_database(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS=0")
        try:
            names = inspect(connection).get_table_names()
            for name in names:
                if name != "alembic_version":
                    connection.exec_driver_sql(f"DELETE FROM `{name}`")
        finally:
            connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS=1")


def _reset_cardbi_schema(connection: Connection) -> None:
    _drop_round_1b_tables(connection)


def _upgrade_test_schema(
    connection: Connection, config: Config, revision: str = "20261008_08"
) -> None:
    def test_definer(_connection, _cursor, statement, parameters, _context, _many):
        return (
            _PRODUCTION_CREATE_DEFINER.sub(r"\1DEFINER=CURRENT_USER", statement, count=1),
            parameters,
        )

    event.listen(connection, "before_cursor_execute", test_definer, retval=True)
    try:
        command.upgrade(config, revision)
    finally:
        event.remove(connection, "before_cursor_execute", test_definer)
