"""Controller-injected root migration capability, never a runtime-role fixture.

Only test_migrations.py can use the exact 3307/cardbi_test root connection from
DASHBOARD_MIGRATION_CONNECTION. The old DASHBOARD_CONNECTION name aliases that
same migration-only key for controller compatibility. No three-account requirement
or grants: minimal runtime-role checks belong to later separate tests. Controller
owns isolation/setup/cleanup; fixtures only validate and rollback. No environment,
engine creation, initialization SQL, local_engine or local_schema fallback.
"""

from collections.abc import Generator
from pathlib import Path

import pytest
from sqlalchemy import Connection, inspect, text

from cardbi.local_validation.dashboard.schema import dashboard_metadata
from cardbi.local_validation.schema import local_metadata

DASHBOARD_MIGRATION_CONNECTION: pytest.StashKey[Connection] = pytest.StashKey()
DASHBOARD_CONNECTION = DASHBOARD_MIGRATION_CONNECTION
_MIGRATION_MODULE = Path(__file__).with_name("test_migrations.py").resolve()


def _checked_connection(request: pytest.FixtureRequest, *, empty: bool) -> Connection:
    if request.node.path.resolve() != _MIGRATION_MODULE:
        raise RuntimeError("Root migration capability is restricted to test_migrations.py")
    connection = request.config.stash.get(DASHBOARD_MIGRATION_CONNECTION, None)
    if connection is None:
        pytest.skip("UNRUN: controller must inject the approved root migration connection")
    url = connection.engine.url
    if url.username != "root":
        raise RuntimeError(
            "Migration fixture requires controller root; runtime roles are forbidden"
        )
    if (url.host, url.port, url.database) != ("127.0.0.1", 3307, "cardbi_test"):
        raise RuntimeError("Dashboard integration refuses any other test endpoint")
    if (
        connection.dialect.name != "mysql"
        or connection.dialect.server_version_info is None
        or connection.dialect.server_version_info[:2] != (8, 4)
    ):
        raise RuntimeError("Dashboard integration requires controller-injected MySQL 8.4")
    authenticated = connection.execute(text("SELECT CURRENT_USER()")).scalar_one()
    if not authenticated.startswith("root@") or not authenticated.partition("@")[2]:
        raise RuntimeError("Migration fixture requires authenticated controller root")
    if connection.execute(text("SELECT DATABASE()")).scalar_one() != "cardbi_test":
        raise RuntimeError("Dashboard integration refuses any other database")
    mode = connection.execute(text("SELECT @@SESSION.sql_mode")).scalar_one()
    if not ({"STRICT_ALL_TABLES", "STRICT_TRANS_TABLES"} & set(mode.split(","))):
        raise RuntimeError("Dashboard integration requires strict SQL mode")
    existing = set(inspect(connection).get_table_names())
    if set(dashboard_metadata.tables) & existing:
        raise RuntimeError(
            "Refusing existing dashboard evidence; controller must isolate each case"
        )
    if empty:
        if (set(local_metadata.tables) | {"local_alembic_version"}) & existing:
            raise RuntimeError("Fresh-upgrade case requires absence of all authored local tables")
    elif (
        "local_alembic_version" not in existing
        or connection.execute(text("SELECT version_num FROM local_alembic_version")).scalar_one()
        != "20261020_l02"
    ):
        raise RuntimeError("Controller must prepare the approved l02 baseline")
    connection.rollback()
    return connection


@pytest.fixture
def dashboard_connection(request: pytest.FixtureRequest) -> Generator[Connection]:
    connection = _checked_connection(request, empty=False)
    try:
        yield connection
    finally:
        # Never delete/drop evidence or attempt account/database cleanup here.
        connection.rollback()


@pytest.fixture
def dashboard_empty_connection(request: pytest.FixtureRequest) -> Generator[Connection]:
    """Same injected capability, but controller presents an absent local inventory."""
    connection = _checked_connection(request, empty=True)
    try:
        yield connection
    finally:
        # Never delete/drop evidence or attempt account/database cleanup here.
        connection.rollback()
