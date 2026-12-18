#!/bin/sh
set -eu
LC_ALL=C
export LC_ALL

readonly CARD_BI_DEV_DATABASE='cardbi_dev'
readonly CARD_BI_TEST_DATABASE='cardbi_test'
readonly MIGRATION_ACCOUNT='cardbi_migration'
readonly INGESTION_ACCOUNT='cardbi_ingestion'
readonly COLLECTOR_ACCOUNT='cardbi_collector'
readonly OPERATOR_ACCOUNT='cardbi_operator'
readonly API_READ_ACCOUNT='cardbi_api_read'
readonly TEST_ACCOUNT='cardbi_test'
readonly P0_DEFINER_ACCOUNT='cardbi_p0_definer'
readonly REPORT_DEFINER_ACCOUNT='cardbi_report_definer'

invalid_password() {
    printf '%s\n' 'invalid database initialization password' >&2
    exit 1
}

password_is_valid() {
    case "$1" in
        ''|*[!A-Za-z0-9_-]*) return 1 ;;
    esac
    password_length=${#1}
    [ "$password_length" -ge 32 ] && [ "$password_length" -le 128 ]
}

validate_passwords() {
    password_is_valid "${CARDBI_MYSQL_ROOT_PASSWORD-}" || invalid_password
    password_is_valid "${CARDBI_MYSQL_MIGRATION_PASSWORD-}" || invalid_password
    password_is_valid "${CARDBI_MYSQL_INGESTION_PASSWORD-}" || invalid_password
    password_is_valid "${CARDBI_MYSQL_COLLECTOR_PASSWORD-}" || invalid_password
    password_is_valid "${CARDBI_MYSQL_OPERATOR_PASSWORD-}" || invalid_password
    password_is_valid "${CARDBI_MYSQL_API_READ_PASSWORD-}" || invalid_password
    password_is_valid "${CARDBI_MYSQL_TEST_PASSWORD-}" || invalid_password
}

validate_passwords

if [ "${1-}" = '--validate' ]; then
    exit 0
fi

MYSQL_PWD="$CARDBI_MYSQL_ROOT_PASSWORD" mysql --protocol=socket --user=root <<SQL
CREATE DATABASE IF NOT EXISTS $CARD_BI_DEV_DATABASE
  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs;
CREATE DATABASE IF NOT EXISTS $CARD_BI_TEST_DATABASE
  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs;

CREATE TABLE IF NOT EXISTS $CARD_BI_DEV_DATABASE.alembic_version (
  version_num VARCHAR(32) NOT NULL,
  CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE USER IF NOT EXISTS '$MIGRATION_ACCOUNT'@'%' IDENTIFIED BY '$CARDBI_MYSQL_MIGRATION_PASSWORD';
CREATE USER IF NOT EXISTS '$INGESTION_ACCOUNT'@'%' IDENTIFIED BY '$CARDBI_MYSQL_INGESTION_PASSWORD';
CREATE USER IF NOT EXISTS '$COLLECTOR_ACCOUNT'@'%' IDENTIFIED BY '$CARDBI_MYSQL_COLLECTOR_PASSWORD';
CREATE USER IF NOT EXISTS '$OPERATOR_ACCOUNT'@'%' IDENTIFIED BY '$CARDBI_MYSQL_OPERATOR_PASSWORD';
CREATE USER IF NOT EXISTS '$API_READ_ACCOUNT'@'%' IDENTIFIED BY '$CARDBI_MYSQL_API_READ_PASSWORD';
CREATE USER IF NOT EXISTS '$TEST_ACCOUNT'@'%' IDENTIFIED BY '$CARDBI_MYSQL_TEST_PASSWORD';
CREATE USER IF NOT EXISTS '$P0_DEFINER_ACCOUNT'@'%' ACCOUNT LOCK;
CREATE USER IF NOT EXISTS '$REPORT_DEFINER_ACCOUNT'@'%' ACCOUNT LOCK;
ALTER USER '$P0_DEFINER_ACCOUNT'@'%' ACCOUNT LOCK;
ALTER USER '$REPORT_DEFINER_ACCOUNT'@'%' ACCOUNT LOCK;

REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$MIGRATION_ACCOUNT'@'%';
GRANT CREATE, ALTER, DROP, INDEX, REFERENCES, SELECT, UPDATE, CREATE VIEW, CREATE ROUTINE, ALTER ROUTINE ON $CARD_BI_DEV_DATABASE.*
  TO '$MIGRATION_ACCOUNT'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON $CARD_BI_DEV_DATABASE.alembic_version
  TO '$MIGRATION_ACCOUNT'@'%';
# Internal migration recovery only; no runtime account receives journal access.
# CREATE permits this exact-table grant before Alembic creates the journal.
GRANT CREATE, SELECT, INSERT, UPDATE, DELETE ON $CARD_BI_DEV_DATABASE.p0_routine_install_journal
  TO '$MIGRATION_ACCOUNT'@'%';
GRANT SET_ANY_DEFINER ON *.* TO '$MIGRATION_ACCOUNT'@'%';
# Definition reads for the authored-body journal, not global SELECT or DML.
GRANT SHOW_ROUTINE ON *.* TO '$MIGRATION_ACCOUNT'@'%';
# Revision10 snapshots routine recipients before DROP/CREATE. Read only the
# privilege metadata columns it consumes; never grant mysql system-table writes.
GRANT SELECT (Db,Routine_name,Routine_type,User,Host,Proc_priv)
  ON mysql.procs_priv TO '$MIGRATION_ACCOUNT'@'%';
# Controlled migration window only: restore existing procedure EXECUTE grants,
# including routines created during a true empty install. Final convergence
# revokes this schema grant and restores only the maintenance EXECUTE allowlist.
GRANT EXECUTE, ALTER ROUTINE ON $CARD_BI_DEV_DATABASE.* TO '$MIGRATION_ACCOUNT'@'%' WITH GRANT OPTION;
SET @cardbi_downgrade_gate_exists = (
  SELECT COUNT(*)
  FROM information_schema.ROUTINES
  WHERE ROUTINE_SCHEMA='$CARD_BI_DEV_DATABASE'
    AND ROUTINE_NAME='assert_p0_downgrade_safe'
    AND ROUTINE_TYPE='PROCEDURE'
);
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.assert_p0_downgrade_safe TO ''$MIGRATION_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$INGESTION_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$COLLECTOR_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$OPERATOR_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$API_READ_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$TEST_ACCOUNT'@'%';
GRANT ALL PRIVILEGES ON $CARD_BI_TEST_DATABASE.* TO '$TEST_ACCOUNT'@'%';
# Test routines use CURRENT_USER. Keep only the required metadata columns;
# grant restoration requires a separately approved temporary admin window.
GRANT SELECT (Db,Routine_name,Routine_type,User,Host,Proc_priv)
  ON mysql.procs_priv TO '$TEST_ACCOUNT'@'%';
# Bootstrap closes old cross-schema grants. Final convergence installs only
# development grants after migration, while this identity remains locked.
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$P0_DEFINER_ACCOUNT'@'%';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$REPORT_DEFINER_ACCOUNT'@'%';
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.assert_p0_downgrade_safe TO ''$P0_DEFINER_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_continuation_audit TO ''$P0_DEFINER_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_managed_node_approval TO ''$P0_DEFINER_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_execution_intent TO ''$P0_DEFINER_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_campaign_unit TO ''$P0_DEFINER_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT SELECT ON $CARD_BI_DEV_DATABASE.p0_campaign TO ''$P0_DEFINER_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_package TO ''$P0_DEFINER_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
SET @cardbi_downgrade_gate_grant_sql = IF(
  @cardbi_downgrade_gate_exists = 1,
  'GRANT SELECT ON $CARD_BI_DEV_DATABASE.smartbi_extraction_attempt TO ''$P0_DEFINER_ACCOUNT''@''%''',
  'DO 0'
);
PREPARE cardbi_downgrade_gate_grant FROM @cardbi_downgrade_gate_grant_sql;
EXECUTE cardbi_downgrade_gate_grant;
DEALLOCATE PREPARE cardbi_downgrade_gate_grant;
FLUSH PRIVILEGES;
SQL
