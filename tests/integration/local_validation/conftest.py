"""Local-only fixtures. No inherited formal-schema cleanup or automatic SQL."""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import enumerate as active_threads
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.pool import NullPool

from cardbi.config.database import DatabaseRole, DatabaseSettings, TlsMode, create_mysql_url
from cardbi.local_validation.contracts import (
    LocalPlan,
    LocalPolicy,
    LocalReportSpec,
    LocalReuseKey,
    LocalUnit,
)
from tests.helpers.local_validation import filters, principal

ROOT = Path(__file__).resolve().parents[3]


def assert_local_test_workers_stopped() -> None:
    """Never erase synthetic SQL evidence beneath an unfinished local Worker."""
    if any(
        thread.is_alive() and thread.name.startswith("cardbi-local-") for thread in active_threads()
    ):
        raise RuntimeError("LOCAL_TEST_WORKER_ACTIVE_EVIDENCE_RETAINED")


def synthetic_plan() -> LocalPlan:
    now = datetime.now(UTC)
    request = LocalReportSpec(filters().window, None, filters().institution_ids, filters())
    identity = uuid4().hex
    return LocalPlan(
        identity,
        principal().actor_ref,
        request,
        "a" * 64,
        "synthetic-coverage",
        "synthetic-binding",
        "b" * 64,
        "c" * 64,
        LocalPolicy(),
        tuple(
            LocalUnit(
                uuid4().hex,
                LocalReuseKey(
                    key, "synthetic-binding", "b" * 64, "c" * 64, "parser-v1", "dedup-v1"
                ),
                i,
            )
            for i, key in enumerate(request.launch_keys)
        ),
        now,
        now + timedelta(minutes=10),
        "d" * 64,
    )


def migration_config() -> Config:
    return Config(str(ROOT / "local-alembic.ini"))


@pytest.fixture
def local_engine() -> Generator[Engine]:
    settings = DatabaseSettings.from_env(DatabaseRole.TEST)
    url = create_mysql_url(settings)
    if (settings.profile, url.host, url.port, url.database, url.username, settings.tls_mode) != (
        "local",
        "127.0.0.1",
        3307,
        "cardbi_test",
        "cardbi_test",
        TlsMode.OFF,
    ):
        raise RuntimeError("Local SQL tests require the exact dedicated test endpoint")
    engine = create_engine(url, poolclass=NullPool)
    with engine.connect() as connection:
        if connection.exec_driver_sql("SELECT DATABASE(), CURRENT_USER()").one() != (
            "cardbi_test",
            "cardbi_test@%",
        ):
            raise RuntimeError("Local SQL test identity refused")
        if not connection.exec_driver_sql("SELECT VERSION()").scalar_one().startswith("8.4."):
            raise RuntimeError("Local SQL tests require MySQL 8.4")
        mode = connection.exec_driver_sql("SELECT @@SESSION.sql_mode").scalar_one()
        if "STRICT_TRANS_TABLES" not in mode and "STRICT_ALL_TABLES" not in mode:
            raise RuntimeError("Local SQL tests require strict mode")
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def local_schema(local_engine: Engine) -> Generator[Engine]:
    from cardbi.local_validation.schema import local_metadata

    names = set(local_metadata.tables) | {"local_alembic_version"}
    with local_engine.connect() as connection:
        if names & set(inspect(connection).get_table_names()):
            raise RuntimeError(
                "Refusing to replace existing local evidence; controller must isolate it"
            )
        config = migration_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
        connection.commit()
    try:
        yield local_engine
    finally:
        # Exact authored tables only; test evidence, never formal tables or wildcard names.
        assert_local_test_workers_stopped()
        with local_engine.begin() as connection:
            for table in reversed(local_metadata.sorted_tables):
                if table.name == "local_source_unit":
                    connection.execute(table.update().values(active_attempt_id=None))
            for table in reversed(local_metadata.sorted_tables):
                if table.name == "local_source_attempt":
                    from sqlalchemy import select

                    identities = (
                        connection.execute(
                            select(table.c.attempt_id).order_by(table.c.ordinal.desc())
                        )
                        .scalars()
                        .all()
                    )
                    for identity in identities:
                        connection.execute(table.delete().where(table.c.attempt_id == identity))
                else:
                    connection.execute(table.delete())
        with local_engine.connect() as connection:
            config = migration_config()
            config.attributes["connection"] = connection
            command.downgrade(config, "base")
            connection.commit()
            connection.exec_driver_sql("DROP TABLE local_alembic_version")
            connection.commit()
