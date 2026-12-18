"""Real MySQL regressions for the test identity's definer isolation boundary."""

from collections.abc import Callable
from pathlib import Path
import re
import secrets

import pytest
from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError

from tests.integration.mysql.test_p0_current_authorization import _test_admin_sql


pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[3]


def test_test_account_has_no_global_definer_privilege(mysql_admin_connection: Connection) -> None:
    grants = tuple(mysql_admin_connection.exec_driver_sql("SHOW GRANTS").scalars())
    assert all(" ON *.* " not in grant or "USAGE ON *.*" in grant for grant in grants)


def test_test_account_cannot_create_a_production_definer(
    mysql_admin_connection: Connection,
) -> None:
    try:
        with pytest.raises(DBAPIError) as error:
            mysql_admin_connection.exec_driver_sql(
                "CREATE DEFINER='cardbi_p0_definer'@'%%' PROCEDURE isolation_forbidden() "
                "SQL SECURITY DEFINER SELECT COUNT(*) FROM cardbi_dev.p0_campaign"
            )
        assert error.value.orig.args[0] == 1227
    finally:
        mysql_admin_connection.rollback()
        mysql_admin_connection.exec_driver_sql("DROP PROCEDURE IF EXISTS isolation_forbidden")
        mysql_admin_connection.commit()


def test_production_definer_has_no_test_database_privileges() -> None:
    grants = _test_admin_sql("SHOW GRANTS FOR 'cardbi_p0_definer'@'%';")
    assert "`cardbi_test`" not in grants
    assert not re.search(r"GRANT (?!USAGE)[^\n]+ ON \*\.\*", grants)
    count = _test_admin_sql(
        "SELECT (SELECT COUNT(*) FROM mysql.db WHERE User='cardbi_p0_definer' "
        "AND Host='%' AND Db='cardbi_test') + "
        "(SELECT COUNT(*) FROM mysql.tables_priv WHERE User='cardbi_p0_definer' "
        "AND Host='%' AND Db='cardbi_test') + "
        "(SELECT COUNT(*) FROM mysql.columns_priv WHERE User='cardbi_p0_definer' "
        "AND Host='%' AND Db='cardbi_test') + "
        "(SELECT COUNT(*) FROM mysql.procs_priv WHERE User='cardbi_p0_definer' "
        "AND Host='%' AND Db='cardbi_test');"
    )
    assert count.splitlines()[-1] == "0"


def test_test_migration_round_trip_uses_only_test_definers(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    for _ in range(2):
        alembic_upgrade_test("head")
        try:
            rows = mysql_admin_connection.exec_driver_sql(
                "SELECT definer,security_type FROM information_schema.routines "
                "WHERE routine_schema=DATABASE()"
            ).all()
            assert len(rows) == 35
            assert {tuple(row) for row in rows} == {("cardbi_test@%", "DEFINER")}
            mysql_admin_connection.exec_driver_sql("CALL assert_p0_downgrade_safe()")
            mysql_admin_connection.commit()
        finally:
            alembic_downgrade_test("base")
        assert (
            mysql_admin_connection.exec_driver_sql(
                "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()"
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize(
    "script", ["init/01-cardbi-init.sh", "post-migration/02-cardbi-runtime-grants.sh"]
)
def test_grant_programs_remove_stale_test_definer_escalation(
    script: str, migrated_schema: None
) -> None:
    """Execute each real SQL program with disposable principals on cardbi_test."""
    variables = (
        "MIGRATION_ACCOUNT",
        "INGESTION_ACCOUNT",
        "COLLECTOR_ACCOUNT",
        "OPERATOR_ACCOUNT",
        "API_READ_ACCOUNT",
        "TEST_ACCOUNT",
        "P0_DEFINER_ACCOUNT",
        "REPORT_DEFINER_ACCOUNT",
    )
    accounts = {variable: f"cardbi_iso_{index}" for index, variable in enumerate(variables)}
    test_account = accounts["TEST_ACCOUNT"]
    definer = accounts["P0_DEFINER_ACCOUNT"]
    password = secrets.token_hex(32)
    program = (_ROOT / "docker/mysql" / script).read_text(encoding="utf-8")
    sql = program.split("<<SQL\n", 1)[1].rsplit("\nSQL", 1)[0]
    sql = sql.replace("$CARD_BI_DEV_DATABASE", "cardbi_test").replace(
        "$CARD_BI_TEST_DATABASE", "cardbi_test"
    )
    for variable, account in accounts.items():
        sql = sql.replace(f"${variable}", account)
    sql = sql.replace("'cardbi_test'@'%'", f"'{test_account}'@'%'")
    sql = re.sub(r"\$CARDBI_MYSQL_[A-Z_]+_PASSWORD", password, sql)
    if "$" in sql or "cardbi_dev" in sql:
        raise RuntimeError("disposable grant SQL did not remain within cardbi_test")
    try:
        _test_admin_sql(
            "\n".join(
                f"CREATE USER '{account}'@'%' IDENTIFIED BY '{password}';"
                for account in accounts.values()
            )
            + f"\nGRANT SET_ANY_DEFINER ON *.* TO '{test_account}'@'%';"
            + f"\nGRANT ALL PRIVILEGES ON cardbi_test.* TO '{test_account}'@'%';"
            + f"\nGRANT SELECT ON cardbi_test.p0_campaign TO '{test_account}'@'%';"
            + f"\nGRANT SELECT,INSERT,UPDATE,EXECUTE ON cardbi_test.* TO '{definer}'@'%';"
        )
        for _ in range(2):
            _test_admin_sql(sql)
            test_grants = _test_admin_sql(f"SHOW GRANTS FOR '{test_account}'@'%';")
            assert "SET_ANY_DEFINER" not in test_grants
            assert "ALL PRIVILEGES ON `cardbi_test`.*" in test_grants
            assert "GRANT OPTION" not in test_grants
            definer_grants = _test_admin_sql(f"SHOW GRANTS FOR '{definer}'@'%';")
            # Development table grants are intentionally remapped onto the test
            # schema here; separate auxiliary schema-wide grants must be absent.
            assert " ON `cardbi_test`.*" not in definer_grants
    finally:
        _test_admin_sql(
            "\n".join(f"DROP USER IF EXISTS '{account}'@'%';" for account in accounts.values())
        )
