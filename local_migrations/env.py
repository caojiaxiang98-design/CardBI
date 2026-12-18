"""Independent local migrations require an explicitly injected connection.

Deployment code must validate local migration settings before injecting its
engine connection. No formal settings, environment DSN or config-file fallback.
"""

from alembic import context
from sqlalchemy import Connection, inspect

from cardbi.local_validation.schema import local_metadata, local_version_table

config = context.config
connection = config.attributes.get("connection")
if not isinstance(connection, Connection) or connection.dialect.name != "mysql":
    raise RuntimeError("Local migrations require a validated injected MySQL connection")
if context.is_offline_mode():
    raise RuntimeError("Local migration safety checks require an online injected connection")
local_version_table.create(connection, checkfirst=True)
version_options = inspect(connection).get_table_options("local_alembic_version")
if (
    version_options.get("mysql_engine", "").lower() != "innodb"
    or version_options.get("mysql_collate") != "utf8mb4_0900_bin"
):
    raise RuntimeError("Local version table must use InnoDB and explicit binary collation")
context.configure(
    connection=connection, target_metadata=local_metadata, version_table="local_alembic_version"
)
with context.begin_transaction():
    context.run_migrations()
