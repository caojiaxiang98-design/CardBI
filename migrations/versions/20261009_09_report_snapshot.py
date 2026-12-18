"""Add immutable qualified report snapshot storage.

Revision ID: 20261009_09
Revises: 20261008_08
"""

from alembic import op
import sqlalchemy as sa

from migrations.sql.round4_revision09 import (
    DROP_ROUTINES,
    DROP_VIEWS,
    PUBLISHED_VIEW_SQL,
    REPORT_ROUTINE_SQL,
)
from migrations.sql.round4_revision09_tables import CREATE_TABLE_SQL, DROP_TABLE_SQL

revision = "20261009_09"
down_revision = "20261008_08"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in CREATE_TABLE_SQL:
        op.execute(sa.text(statement))
    for statement in REPORT_ROUTINE_SQL:
        op.execute(sa.text(statement))
    for statement in PUBLISHED_VIEW_SQL:
        op.execute(sa.text(statement))


def downgrade() -> None:
    op.get_bind().exec_driver_sql("CALL assert_report_downgrade_safe()")
    for statement in DROP_VIEWS:
        op.execute(sa.text(statement))
    for statement in DROP_ROUTINES:
        op.execute(sa.text(statement))
    for statement in DROP_TABLE_SQL:
        op.execute(sa.text(statement))
