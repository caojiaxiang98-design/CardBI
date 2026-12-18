$ErrorActionPreference = 'Stop'

# Audit existing revision08/09/10 before bootstrap can revoke any runtime grants.
docker exec --env CARDBI_MYSQL_ROOT_PASSWORD cardbi-mysql-84 /bin/sh /cardbi-post-migration/00-cardbi-schema-preflight.sh existing
if ($LASTEXITCODE -ne 0) { throw 'CardBI existing schema preflight failed' }

# Required order: preflight -> bootstrap identities -> migrate schema -> final preflight/grants.
# Revision10's migration principal needs read-only mysql.procs_priv metadata and
# schema-scoped EXECUTE/ALTER ROUTINE grant restoration during this controlled window. The
# initializer provisions these before Alembic; runtime convergence replaces the
# temporary schema grants with three maintenance EXECUTE grants, closing journal
# DML, metadata access and all grant delegation. The internal
# p0_routine_install_journal is migration-only durable restart state. Existing
# SHOW_ROUTINE is window-only metadata access needed to read locked-definer
# bodies; it does not grant global SELECT or any business/runtime privileges.
# preflight validates its checksum and authored source/target bodies before any
# bootstrap revocations; never remove pending recovery state to bypass a failure.
# The fixed isolated test account keeps the required read-only metadata columns.
# Test grant restoration needs separate approved temporary delegation with
# finally-revoke cleanup; provisioning never supplies test GRANT OPTION.
docker exec `
  --env CARDBI_MYSQL_ROOT_PASSWORD `
  --env CARDBI_MYSQL_MIGRATION_PASSWORD `
  --env CARDBI_MYSQL_INGESTION_PASSWORD `
  --env CARDBI_MYSQL_COLLECTOR_PASSWORD `
  --env CARDBI_MYSQL_OPERATOR_PASSWORD `
  --env CARDBI_MYSQL_API_READ_PASSWORD `
  --env CARDBI_MYSQL_TEST_PASSWORD `
  cardbi-mysql-84 /bin/sh /docker-entrypoint-initdb.d/01-cardbi-init.sh
if ($LASTEXITCODE -ne 0) { throw 'CardBI MySQL identity bootstrap failed' }

$env:CARDBI_DATABASE_ROLE = 'migration'
python -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw 'CardBI migration failed' }

docker exec `
  --env CARDBI_MYSQL_ROOT_PASSWORD `
  --env CARDBI_MYSQL_OPERATOR_PASSWORD `
  --env CARDBI_MYSQL_API_READ_PASSWORD `
  cardbi-mysql-84 /bin/sh /cardbi-post-migration/02-cardbi-runtime-grants.sh
if ($LASTEXITCODE -ne 0) { throw 'CardBI runtime grants failed' }

python -m alembic current
if ($LASTEXITCODE -ne 0) { throw 'CardBI migration head verification failed' }
