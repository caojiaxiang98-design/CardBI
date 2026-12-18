"""Add explicit V2 managed capability evidence to P0 controls only."""

from alembic import op
import sqlalchemy as sa

from migrations.sql.p0_revision10 import APPROVAL_COLUMNS, BINDING_COLUMNS, render_routines
from migrations.sql.p0_routine_install import TABLE, MySqlRoutineJournal, install_routines

revision = "20261013_10"
down_revision = "20261009_09"
branch_labels = None
depends_on = None


def _routine_grants() -> list[sa.Row[object]]:
    bind = op.get_bind()
    return list(
        bind.exec_driver_sql(
            "SELECT Routine_name,User,Host,Proc_priv FROM mysql.procs_priv "
            "WHERE Db=DATABASE() AND Routine_type='PROCEDURE'"
        )
    )


def _install(*, legacy: bool = False) -> None:
    old, new = render_routines(legacy=True), render_routines()
    authored = {name: ([old[name], sql] if name in old else [sql]) for name, sql in new.items()}
    install_routines(
        MySqlRoutineJournal(op.get_bind(), authored),
        old if legacy else new,
        "downgrade" if legacy else "upgrade",
    )


def upgrade() -> None:
    # Deployment stops writers. Each DDL commits independently; nullable columns
    # are restartable after partial DDL and never fabricate historical evidence.
    bind = op.get_bind()
    # Fail before any DDL if the migration principal cannot preserve grants.
    _routine_grants()
    for table, columns in (
        ("p0_execution_intent", BINDING_COLUMNS),
        ("p0_managed_node_approval", APPROVAL_COLUMNS),
    ):
        present = {column["name"] for column in sa.inspect(bind).get_columns(table)}
        for name, kind in columns.items():
            if name not in present:
                collate = (
                    " CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin"
                    if kind.startswith("varchar")
                    else ""
                )
                op.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {name} {kind}{collate} NULL"))
    _install()


def downgrade() -> None:
    # All guards run BEFORE any implicitly committing DROP/ALTER. Revision09's
    # report guard remains installed and will also govern a later 09 downgrade.
    bind = op.get_bind()
    for table, columns in (
        ("p0_execution_intent", BINDING_COLUMNS),
        ("p0_managed_node_approval", APPROVAL_COLUMNS),
    ):
        present = {column["name"] for column in sa.inspect(bind).get_columns(table)}
        predicate = " OR ".join(f"{name} IS NOT NULL" for name in columns if name in present)
        if (
            predicate
            and bind.exec_driver_sql(
                f"SELECT EXISTS(SELECT 1 FROM {table} WHERE {predicate})"
            ).scalar_one()
        ):
            raise RuntimeError("P0 capability evidence exists; downgrade refused")
    _install(legacy=True)
    for table, columns in (
        ("p0_execution_intent", BINDING_COLUMNS),
        ("p0_managed_node_approval", APPROVAL_COLUMNS),
    ):
        present = {column["name"] for column in sa.inspect(bind).get_columns(table)}
        for name in reversed(columns):
            if name in present:
                op.drop_column(table, name)
    # Both routine/grant convergence and guarded evidence-column removal are
    # verified before deleting this internal recovery state.
    op.execute(sa.text(f"DROP TABLE {TABLE}"))
