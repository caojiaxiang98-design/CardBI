"""Added-field migration is additive and must not rebuild transaction tables."""
import importlib.util
from io import StringIO

from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_added_fields_are_instant_nullable_and_do_not_pull_unrelated_migrations():
    spec = importlib.util.spec_from_file_location("new_fields_migration",
        "migrations/versions/20261120_23_verified_source_fields.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "20261118_21"
    output = StringIO()
    context = MigrationContext.configure(dialect_name="mysql", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        module.upgrade()
    sql = output.getvalue().upper()
    assert sql.count("ALGORITHM=INSTANT") == 2
    assert "ISSUER_NAME VARCHAR(256) NULL" in sql
    assert "ISSUER_COUNTRY_CODE VARCHAR(16) NULL" in sql
    assert "ACTIVATE_TIME_SOURCE VARCHAR(64) NULL" in sql
    assert "DROP " not in sql and "UPDATE " not in sql and "INSERT " not in sql
