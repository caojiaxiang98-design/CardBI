"""Alembic environment configured exclusively from CardBI database settings."""

from collections.abc import Callable
import os

from alembic import context
from sqlalchemy import Connection, URL, create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from cardbi.config.database import DatabaseRole, DatabaseSettings, create_mysql_url
from cardbi.persistence.schema import metadata
from cardbi.warehouse import schema as _warehouse_schema  # noqa: F401


config = context.config
target_metadata = metadata


def _migration_role() -> DatabaseRole:
    """Require the dedicated migration identity when Alembic opens its own connection."""
    try:
        role = DatabaseRole(os.environ.get("CARDBI_DATABASE_ROLE", DatabaseRole.MIGRATION))
    except ValueError as error:
        raise RuntimeError("Alembic requires the migration database role") from error
    if role is not DatabaseRole.MIGRATION:
        raise RuntimeError("Alembic requires the migration database role")
    return role


def _migration_url() -> URL:
    """Build the migration URL from validated runtime settings, never alembic.ini."""
    return create_mysql_url(DatabaseSettings.from_env(_migration_role()))


def _run_migrations(connection: Connection) -> None:
    """Run the migration transaction against a supplied least-privilege connection."""
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    """Generate SQL using the validated migration URL without consulting config-file URLs."""
    context.configure(
        url=_migration_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run online migrations using either an injected test connection or migration settings."""
    supplied_connection = config.attributes.get("connection")
    if isinstance(supplied_connection, Connection):
        _run_migrations(supplied_connection)
        return

    engine: Engine = create_engine(_migration_url(), poolclass=NullPool)
    try:
        with engine.connect() as connection:
            _run_migrations(connection)
    finally:
        engine.dispose()


def _run_selected_mode() -> Callable[[], None]:
    """Keep the import-time Alembic entry point small and directly testable by Alembic."""
    return run_migrations_offline if context.is_offline_mode() else run_migrations_online


_run_selected_mode()()
