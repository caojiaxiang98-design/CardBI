# Round 1B MySQL Input Commit Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Persist Round 1A `card_order2.v1` results into MySQL 8.4 as auditable, idempotent ODS/input-version commits with safe failure evidence and recovery.

**Architecture:** Keep parsing and classification database-free, map accepted records into a normalized persistence DTO, and commit immutable row versions plus a fixed input-version manifest through a repository service. Alembic owns DDL; short SQLAlchemy Core transactions own DML; a dedicated loopback-only Docker MySQL 8.4 supplies real integration evidence.

**Tech Stack:** Python 3.14.7, MySQL 8.4, Docker Compose, SQLAlchemy 2.0.54, Alembic 1.20.0, PyMySQL 1.2.3, Pydantic 2.13.5, pytest 9.1.1, Ruff 0.15.6, mypy 1.19.1.

**Spec:** `docs/superpowers/specs/2026-09-22-round-1b-mysql-input-commit-design.md`

## Global Constraints

- Use only MySQL 8.4, InnoDB, strict SQL mode, `utf8mb4`, and `utf8mb4_0900_bin` for exact source identifiers.
- Bind the local service only to `127.0.0.1:3307`; do not touch the existing service on port `3306` or any non-CardBI container, volume, or network.
- Keep `cardbi_dev` and `cardbi_test` separate. Tests may rebuild only CardBI objects in `cardbi_test`.
- Use distinct migration, ingestion, and test accounts. Application code must never use the root account.
- Load credentials and DSNs only from process environment or the ignored local `.env`; commit placeholders only.
- Preserve Round 1A schema, validation, deduplication, and RAW immutability contracts. Version the parser/candidate identity when adding the approved 63-integer-digit persistence bound.
- Persist accepted analytical fields as ordinary typed columns. Never persist full PAN, `authorization_code`, raw row payload, local path, system reference number, third-party order number, or plain system trace number.
- Use a deterministic candidate-key digest for persistence identities and safe findings; errors and representations must not expose its source values.
- Use `Decimal`/MySQL `DECIMAL`, UTC timestamps, and exact strings for source identifiers. Do not use float money or integer business IDs.
- Never use `REPLACE INTO`; do not use generic upsert to select a fact winner or hide conflicts.
- DDL is Alembic-only and never runs inside ingestion DML transactions.
- Only a confirmed input commit advances the extraction checkpoint. Round 1B has no report snapshot or publication pointer.
- Use TDD for every behavior. Tests and committed fixtures contain no real/production CSV, credentials, card data, authorization data, merchant data, order data, or production identifier; explicitly synthetic masked-card and full-PAN negative values remain allowed.
- Do not invoke SmartBI, add GBK fallback, build DWD/DWS/ADS, calculate metrics, expose APIs, or render reports in this round.

## Review Focus

- Two concurrent workers committing the same input version must converge to one immutable commit and one checkpoint state; Task 7 includes the concurrency test.
- A database exception containing a DSN/password/path or sensitive source value must become a safe typed error with no leakage; Tasks 2 and 5 include negative redaction tests.
- MySQL collation must not collapse source IDs that differ only by case or trailing characters; Tasks 3 and 4 include exact-identity integration tests.
- An unknown commit outcome must be resolved from ledger, membership, current pointers, and checkpoint before any retry; Task 7 includes both committed and rolled-back simulations.
- A zero-row input version must commit without row members while retaining complete batch lineage and advancing only the correct checkpoint; Task 6 includes the end-to-end test.

---

## File Structure

```text
compose.yaml                                  # isolated local MySQL 8.4 service
pylock.toml                                   # Python 3.14/Windows dependency lock
docker/mysql/init/01-cardbi-init.sh           # creates databases/accounts/grants from env
alembic.ini                                   # migration entry point; no committed URL
migrations/
├── env.py                                    # loads migration settings from environment
├── script.py.mako
└── versions/20260922_01_input_commit.py       # initial Round 1B schema
src/cardbi/
├── config/database.py                        # validated DB/TLS/pool/retry settings
├── persistence/
│   ├── __init__.py
│   ├── errors.py                             # safe repository errors and retry classes
│   ├── schema.py                             # SQLAlchemy Core metadata/tables
│   ├── models.py                             # immutable persistence commands/results
│   ├── mapping.py                            # Round 1A result → safe normalized commands
│   ├── repository.py                         # ledger, findings, ODS/input DML
│   └── service.py                            # retries and unknown-outcome recovery
└── observability/safe_events.py              # aggregate DB commit stages only
tests/
├── unit/persistence/
│   ├── test_database_settings.py
│   ├── test_schema.py
│   ├── test_mapping.py
│   ├── test_errors.py
│   ├── test_service.py
│   └── helpers.py                            # defined synthetic factories and failure fakes
├── contract/test_input_commit_contract.py
└── integration/mysql/
    ├── conftest.py
    ├── test_migrations.py
    ├── test_input_commit.py
    ├── test_recovery_and_concurrency.py
    ├── test_privileges.py
    └── test_query_plans.py
```

### Task 1: Versioned Round 1A Persistence Boundary

**Files:**
- Modify: `src/cardbi/ingestion/card_order2/schema.py`
- Modify: `src/cardbi/ingestion/card_order2/parsing.py`
- Modify: `src/cardbi/ingestion/card_order2/deduplication.py`
- Modify: `tests/unit/card_order2/test_parsing.py`
- Modify: `tests/unit/card_order2/test_deduplication.py`
- Modify: `tests/unit/card_order2/test_input_version.py`
- Modify: `tests/contract/test_card_order2_ingestion.py`

**Interfaces:**
- Consumes: Round 1A money parser and deterministic candidate builder.
- Produces: `CARD_ORDER2_PARSER_VERSION = "card_order2.parser.v2"`; a maximum of 63 integer digits plus exactly two fractional digits for nonzero money; and `ClassificationResult.parsed_records: tuple[CardOrder2Record, ...]` with `repr=False`.

- [x] **Step 1: Write failing boundary and version tests**

```python
def test_money_accepts_mysql_decimal_65_2_maximum():
    value = "9" * 63 + ".99"
    result = parse_card_order2_row(2, synthetic_row(**{"交易金额": value}))
    assert isinstance(result, CardOrder2Record)
    assert result.amount == Decimal(value)

def test_money_rejects_more_than_63_integer_digits_safely():
    value = "9" * 64 + ".00"
    result = parse_card_order2_row(2, synthetic_row(**{"交易金额": value}))
    assert result == RowIssue(2, RowIssueCode.INVALID_MONEY)
    assert value not in repr(result)

def test_parser_rule_version_is_incremented_for_money_bound():
    assert CARD_ORDER2_PARSER_VERSION == "card_order2.parser.v2"

def test_classification_retains_every_typed_record_for_persistence():
    result = classify_rows(BATCH, (record(2, "key", "a" * 64), record(3, "key", "b" * 64)))
    assert [item.row_number for item in result.parsed_records] == [2, 3]
    assert all(item.classification is RowClassification.CONFLICT for item in result.rows)
    assert "parsed_records" not in repr(result)
```

- [x] **Step 2: Run and observe the upper-bound/version failures**

Run: `python -m pytest tests/unit/card_order2/test_parsing.py tests/unit/card_order2/test_deduplication.py tests/unit/card_order2/test_input_version.py -q`
Expected: FAIL because 64 integer digits are accepted, the parser version is still v1, and
`ClassificationResult` has no `parsed_records`.

- [x] **Step 3: Enforce the bound and increment the parser version**

Use a bounded money regex and Decimal validation; retain exact-two-decimal and canonical-zero
behavior. Do not round or truncate. The existing candidate builder already binds parser version,
so its deterministic identity changes without adding an independent identity formula.

Extend `ClassificationResult` with a frozen tuple of every `CardOrder2Record` input sorted by row
number and declared with `field(repr=False)`. Accepted/duplicate/conflict classifications associate
through row number. Do not retain raw `RowIssue` values beyond existing safe issue metadata. Update
all direct constructors and prove a 100,000-character sensitive field cannot enter result repr.

- [x] **Step 4: Run focused and contract tests**

Run: `python -m pytest tests/unit/card_order2 tests/contract/test_card_order2_ingestion.py -q`
Expected: all pass.

- [x] **Step 5: Commit**

```powershell
git add src/cardbi/ingestion/card_order2/schema.py src/cardbi/ingestion/card_order2/parsing.py src/cardbi/ingestion/card_order2/deduplication.py tests/unit/card_order2/test_parsing.py tests/unit/card_order2/test_deduplication.py tests/unit/card_order2/test_input_version.py tests/contract/test_card_order2_ingestion.py
git commit -m "feat: expose versioned persistence records"
```

### Task 2: Isolated MySQL Environment, Dependencies, Lock, and Settings

**Files:**
- Create: `compose.yaml`
- Create: `docker/mysql/init/01-cardbi-init.sh`
- Modify: `.env.example`
- Modify: `pyproject.toml`
- Create: `pylock.toml`
- Modify: `src/cardbi/config/__init__.py`
- Create: `src/cardbi/config/database.py`
- Create: `tests/unit/persistence/test_database_settings.py`
- Create: `tests/unit/persistence/helpers.py`
- Modify: `docs/依赖说明.md`

**Interfaces:**
- Consumes: process environment only.
- Produces: `DatabaseRole`, `TlsMode`, `DatabaseSettings.from_env(role)`, and `create_mysql_url(settings) -> URL` without stringifying secrets.

`tests/unit/persistence/helpers.py` defines
`set_database_env(monkeypatch: pytest.MonkeyPatch, *, profile="local", host="127.0.0.1", port="3307", tls="off", password="${SYNTHETIC_PASSWORD}", role=DatabaseRole.INGESTION) -> None`;
later unit tasks add their complete synthetic factories and fakes to this file.

- [x] **Step 1: Write failing settings and redaction tests**

```python
def test_local_ingestion_settings_require_loopback_and_explicit_tls_off(monkeypatch):
    set_database_env(monkeypatch, profile="local", host="127.0.0.1", port="3307", tls="off")
    settings = DatabaseSettings.from_env(DatabaseRole.INGESTION)
    assert settings.host == "127.0.0.1"
    assert settings.port == 3307
    assert settings.tls_mode is TlsMode.OFF

def test_production_rejects_tls_without_identity_verification(monkeypatch):
    set_database_env(monkeypatch, profile="production", tls="off")
    with pytest.raises(DatabaseSettingsError, match="database settings are invalid"):
        DatabaseSettings.from_env(DatabaseRole.INGESTION)

def test_url_repr_and_error_do_not_expose_password(monkeypatch):
    set_database_env(monkeypatch, password="${SYNTHETIC_PASSWORD}")
    url = create_mysql_url(DatabaseSettings.from_env(DatabaseRole.INGESTION))
    assert "${SYNTHETIC_PASSWORD}" not in repr(url)
    assert url.render_as_string(hide_password=(True)).endswith("/cardbi_dev")
```

- [x] **Step 2: Run tests and observe missing database settings interfaces**

Run: `python -m pytest tests/unit/persistence/test_database_settings.py -q`
Expected: FAIL because `cardbi.config.database` does not exist.

- [x] **Step 3: Pin dependencies and implement typed settings**

Add exact runtime dependencies:

```toml
"SQLAlchemy==2.0.54",
"alembic==1.20.0",
"PyMySQL==1.2.3",
```

`DatabaseSettings` is a frozen dataclass containing profile, host, port, database, username,
password, TLS mode/CA path, pool size/overflow/wait/recycle, connect/read/write timeouts,
statement timeout, lock-wait timeout, and bounded retry count/backoff. Parse exact integers and
closed enums without echoing input. Construct SQLAlchemy `URL` with `URL.create(...)`, never string
interpolation. Production requires `VERIFY_IDENTITY` plus an absolute CA path.

- [x] **Step 4: Add isolated Compose and initialization contract**

`compose.yaml` defines only `cardbi-mysql-84`, publishes `127.0.0.1:3307:3306`, uses a
`cardbi_mysql84_data` named volume, a project network, MySQL strict modes, health check, and
environment substitutions with `:?required` for every password. Database and account names are
fixed script constants. Passwords must match `^[A-Za-z0-9_-]{32,128}$`; the script rejects all
other text before SQL execution and passes accepted values through MySQL client variables/quoted
single-quoted SQL literals after the alphabet check; because the accepted alphabet excludes quote,
backslash, whitespace, delimiter, and control characters, no accepted password can change SQL
syntax. Tests invoke the validation
entry point with quotes, semicolons, whitespace/control characters, and an extra-statement payload
and assert fail-closed behavior without echo. The script never prints secrets.

Before starting it, run:

```powershell
docker ps --format "{{.Names}} {{.Ports}}"
docker volume ls --format "{{.Name}}"
docker network ls --format "{{.Name}}"
```

Expected: port 3307 and the selected CardBI resource names are unused.

- [x] **Step 5: Generate local secrets and create ignored `.env`**

Generate independent high-entropy values with PowerShell/.NET cryptographic APIs, write only the
approved `CARDBI_MYSQL_*` keys into `D:\Projects\CardBI\.env`, and verify `git check-ignore .env`.
Do not display the values in terminal output or tool responses.

- [x] **Step 6: Start only the CardBI service and verify isolation**

Run: `docker compose up -d cardbi-mysql-84`
Expected: `cardbi-mysql-84` becomes healthy on `127.0.0.1:3307`; the existing port-3306 container
keeps the same ID, state, and mounts observed before startup.

- [x] **Step 7: Generate and verify the dependency lock**

Run:

```powershell
python -m pip lock . --group dev -o pylock.toml
python -m pip install --dry-run -r pylock.toml
```

Expected: `pylock.toml` locks all transitive dependencies for Python 3.14/Windows, includes the
three exact database dependencies, and the dry run resolves without a different version.

- [x] **Step 8: Install dependencies and pass focused tests**

Run:

```powershell
python -m pip install -e ".[dev]"
python -m pytest tests/unit/persistence/test_database_settings.py -q
python -m ruff check src tests
python -m mypy src
```

Expected: all commands pass.

- [x] **Step 9: Commit**

```powershell
git add compose.yaml docker/mysql/init/01-cardbi-init.sh .env.example pyproject.toml pylock.toml src/cardbi/config/__init__.py src/cardbi/config/database.py tests/unit/persistence/helpers.py tests/unit/persistence/test_database_settings.py docs/依赖说明.md
git commit -m "feat: configure isolated mysql persistence"
```

### Task 3: SQLAlchemy Core Schema and Safe Persistence Models

**Files:**
- Create: `src/cardbi/persistence/__init__.py`
- Create: `src/cardbi/persistence/errors.py`
- Create: `src/cardbi/persistence/schema.py`
- Create: `src/cardbi/persistence/models.py`
- Create: `tests/unit/persistence/test_schema.py`
- Create: `tests/unit/persistence/test_errors.py`

**Interfaces:**
- Consumes: `BatchIdentity`, `RowClassification`, and version constants.
- Produces: `metadata`, nine named `Table` objects, `AttemptStatus`, `CommitDisposition`, `InputCommitCommand`, `InputCommitResult`, `SafePersistenceError`, and `classify_mysql_error(error) -> RetryDecision`.

- [x] **Step 1: Write failing schema invariant tests**

```python
EXPECTED_TABLES = {
    "ingestion_batch", "ingestion_attempt", "ods_card_order_version",
    "ods_card_order_conflict_version",
    "ods_card_order_current", "ingestion_row_finding", "input_version",
    "input_version_member", "ingestion_checkpoint",
}

def test_schema_has_exact_round_1b_tables_and_mysql_types():
    assert set(metadata.tables) == EXPECTED_TABLES
    amount = metadata.tables["ods_card_order_version"].c.amount.type
    assert isinstance(amount, DECIMAL)
    assert (amount.precision, amount.scale) == (65, 2)

def test_schema_contains_no_plain_trace_or_prohibited_columns():
    names = {column.name for table in metadata.tables.values() for column in table.columns}
    assert not names & {"system_trace_no", "authorization" + "_code", "pan", "raw_values"}
```

- [x] **Step 2: Run and observe missing schema**

Run: `python -m pytest tests/unit/persistence/test_schema.py tests/unit/persistence/test_errors.py -q`
Expected: FAIL on missing persistence package.

- [x] **Step 3: Define the normalized tables**

Use naming conventions for deterministic constraints. Define exact binary-collated `VARCHAR`
business identities, unsigned internal numeric keys where needed, `BINARY(32)` digests, UTC
`DATETIME(6)`, `DECIMAL(65,2)`, closed string statuses with `CHECK` constraints, foreign keys, and
unique constraints for batch identity, attempt `(batch_id, run_id, attempt_number)`, immutable row
identity, input version ID, membership, and checkpoint `(source_resource_id, institution_id)`.

The accepted and conflict-version tables store the same approved typed analytics fields:
transaction time source/UTC/precision,
institution ID/name, payment channel/type IDs and names, owning channel ID/name, merchant ID/name,
transaction type, card type, currency, amount text/value, status, BIN6, masked-card group, amount
band, 3DS fee text/value/tag, payment response code/description, and risk response code/description.
It stores candidate-key and canonical-row digests but no plain trace, references, order number,
`authorization_code`, full PAN, or raw tuple. Both include source resource ID, institution ID,
first-observed batch ID/run ID, RAW SHA-256, observed-at and committed-at UTC timestamps. Accepted
versions gain complete reusable lineage through `input_version_member`; conflict versions retain
their own attempt/batch lineage and can never be referenced by current or membership foreign keys.

- [x] **Step 4: Implement immutable command/result and safe errors**

`InputCommitCommand` binds attempt identity, the Round 1A result, RAW size/hash, timestamps, and safe
aliases. Its constructor rejects mismatched batch/candidate/run identities. `InputCommitResult`
returns only disposition, input version ID, counts, and checkpoint date. All reprs are allowlisted.

Map MySQL deadlock 1213, lock timeout 1205, and classified connection loss to retryable decisions;
map authentication, permission, schema, integrity, and all unknown errors to nonretryable safe codes.

- [x] **Step 5: Run focused tests and static gates**

Run:

```powershell
python -m pytest tests/unit/persistence/test_schema.py tests/unit/persistence/test_errors.py -q
python -m ruff check src/cardbi/persistence tests/unit/persistence
python -m mypy src/cardbi/persistence
```

Expected: all pass.

- [x] **Step 6: Commit**

```powershell
git add src/cardbi/persistence tests/unit/persistence/test_schema.py tests/unit/persistence/test_errors.py
git commit -m "feat: define mysql input commit schema"
```

### Task 4: Alembic Migration and Least-Privilege Verification

**Files:**
- Create: `alembic.ini`
- Create: `migrations/env.py`
- Create: `migrations/script.py.mako`
- Create: `migrations/versions/20260922_01_input_commit.py`
- Create: `tests/integration/mysql/conftest.py`
- Create: `tests/integration/mysql/test_migrations.py`
- Create: `tests/integration/mysql/test_privileges.py`

**Interfaces:**
- Consumes: migration/test database settings and `persistence.schema.metadata`.
- Produces: revision `20260922_01`; `mysql_test_url(role) -> URL` that refuses any database except
  literal `cardbi_test`; `alembic_config_for_test() -> Config`; `alembic_upgrade_test(revision)`;
  `alembic_downgrade_test(revision)`; `mysql_admin_connection`, `ingestion_connection`,
  `mysql_engine`, `clean_schema`, and `migrated_schema` fixtures. Test teardown drops only tables
  returned by Round 1B metadata from literal `cardbi_test`.

- [x] **Step 1: Write failing migration tests**

```python
def test_upgrade_creates_exact_schema_and_downgrade_removes_it(mysql_admin_connection):
    alembic_upgrade_test("head")
    assert inspect(mysql_admin_connection).get_table_names() == sorted(EXPECTED_TABLES | {"alembic_version"})
    alembic_downgrade_test("base")
    assert inspect(mysql_admin_connection).get_table_names() == []

def test_ingestion_account_cannot_create_or_drop_tables(ingestion_connection):
    with pytest.raises(DBAPIError):
        ingestion_connection.exec_driver_sql("CREATE TABLE forbidden_ddl (id BIGINT PRIMARY KEY)")
```

- [x] **Step 2: Run against healthy MySQL and observe missing Alembic setup**

Run: `python -m pytest tests/integration/mysql/test_migrations.py tests/integration/mysql/test_privileges.py -q`
Expected: FAIL because migration configuration/revision is absent.

- [x] **Step 3: Implement environment-driven Alembic and initial revision**

`migrations/env.py` obtains a SQLAlchemy URL from `DatabaseSettings` and never reads a URL from
`alembic.ini`. The revision explicitly creates all nine tables with `mysql_engine="InnoDB"`,
`mysql_charset="utf8mb4"`, and `mysql_collate="utf8mb4_0900_bin"`, then creates documented indexes.
Downgrade drops only these tables in reverse foreign-key order.

- [x] **Step 4: Add exact identity/type/strict-mode tests**

Verify IDs differing by case remain distinct, leading-zero IDs round-trip unchanged, Chinese text
round-trips, UTC/source text are retained, `DECIMAL(65,2)` is exact, excess scale/overflow fails,
invalid dates fail, every table is InnoDB/utf8mb4 with the expected collation, and SQL mode includes
strict and invalid-date protections.

- [x] **Step 5: Run forward/downgrade/forward and privilege suite**

Run the destructive forward/downgrade/forward cycle only through the literal-test-database helpers:

```powershell
python -m pytest tests/integration/mysql/test_migrations.py tests/integration/mysql/test_privileges.py -q
```

Then migrate development in a separate non-destructive command with both role and database explicit:

```powershell
$env:CARDBI_DATABASE_ROLE="migration"
$env:CARDBI_DATABASE_NAME="cardbi_dev"
python -m alembic upgrade head
```

Expected: tests pass against literal `cardbi_test`; the separate command upgrades `cardbi_dev` to
head. No plan or acceptance command ever downgrades `cardbi_dev`.

- [x] **Step 6: Scan migration SQL for prohibited constructs and commit**

Run: `rg -n "REPLACE INTO|ON CONFLICT|RETURNING|JSONB|CREATE TABLE.*PostgreSQL" migrations src/cardbi/persistence`
Expected: no matches.

```powershell
git add alembic.ini migrations tests/integration/mysql
git commit -m "feat: migrate mysql input commit tables"
```

### Task 5: Round 1A Mapping and Safe Failure Evidence

**Files:**
- Create: `src/cardbi/persistence/mapping.py`
- Create: `tests/unit/persistence/test_mapping.py`
- Create: `tests/contract/test_input_commit_contract.py`

**Interfaces:**
- Consumes: `CardOrder2IngestionResult`, `VerifiedRawPackage`, exact column index, and attempt metadata.
- Produces: `build_input_commit_command(...) -> InputCommitCommand`, immutable
  `PersistedCardOrderVersion`, `PersistedConflictVersion`, and `RowFindingCommand` values.

`tests/unit/persistence/helpers.py` adds `synthetic_verified_result(...)`,
`noncommittable_result(...)`, `two_version_conflict_result(...)`, and
`synthetic_attempt_metadata(...)` with exact return types used by
these tests; all values are explicitly synthetic and every sensitive field can be overridden.

- [x] **Step 1: Write failing mapping/redaction tests**

```python
def test_mapping_excludes_sensitive_source_fields(synthetic_verified_result):
    command = build_input_commit_command(*synthetic_verified_result)
    serialized = repr(command)
    for value in ("secret-trace", "secret-auth", "secret-order", "411111******1111"):
        assert value not in serialized
    assert not hasattr(command.accepted_versions[0], "authorization_code")

def test_conflict_and_quarantine_become_safe_findings(noncommittable_result):
    command = build_input_commit_command(*noncommittable_result)
    assert command.candidate is None
    assert command.conflict_versions
    assert {finding.classification for finding in command.findings} == {
        RowClassification.CONFLICT, RowClassification.QUARANTINED
    }

def test_every_in_batch_conflict_has_a_typed_persistable_version(two_version_conflict_result):
    command = build_input_commit_command(*two_version_conflict_result)
    assert len(command.conflict_versions) == 2
    assert {item.canonical_digest for item in command.conflict_versions} == {"a" * 64, "b" * 64}
    assert "synthetic-sensitive-trace" not in repr(command)
```

- [x] **Step 2: Run and observe missing mapper**

Run: `python -m pytest tests/unit/persistence/test_mapping.py tests/contract/test_input_commit_contract.py -q`
Expected: FAIL because mapping interfaces do not exist.

- [x] **Step 3: Implement deterministic privacy-minimizing mapping**

Join `classification.rows` to `classification.parsed_records` strictly by unique row number; reject
missing, duplicate, or digest-mismatched associations as a safe contract error. Derive
candidate-key digest from a domain-separated length-prefixed UTF-8 encoding of source ID,
institution ID, and system trace; derive row-version ID from candidate-key digest plus canonical
row digest. Map accepted records and every typed in-batch conflict version to the approved
analytical columns named in Task 3. Findings contain row number,
classification, safe issue code, candidate-key digest when available, and canonical digest when
available. No command/repr/error contains raw values or local paths.

- [x] **Step 4: Add 100,000-character, Unicode, zero-row, and immutable-command tests**

Exercise very long synthetic trace/order/merchant values, Chinese text, empty batch, multiple
currencies, duplicate-only, conflict, quarantine, and attempted mutation. Assert deterministic IDs,
bounded safe repr, exact Decimal/time values, and no source-sensitive substring leakage.

- [x] **Step 5: Run tests and commit**

Run: `python -m pytest tests/unit/persistence/test_mapping.py tests/contract/test_input_commit_contract.py -q`
Expected: PASS.

```powershell
git add src/cardbi/persistence/mapping.py tests/unit/persistence/test_mapping.py tests/contract/test_input_commit_contract.py
git commit -m "feat: map ingestion results for persistence"
```

### Task 6: Atomic Repository Commit and Idempotent Replay

**Files:**
- Create: `src/cardbi/persistence/repository.py`
- Modify: `src/cardbi/persistence/__init__.py`
- Create: `tests/integration/mysql/test_input_commit.py`

**Interfaces:**
- Consumes: `Connection`, `InputCommitCommand`.
- Produces: `MySqlInputCommitRepository.commit(command) -> InputCommitResult` and `inspect_commit(input_version_id) -> CommitEvidence`.

`tests/integration/mysql/conftest.py` defines `repository`, `committable_command`,
`conflict_command`, `first_day_command`, `next_day_changed_same_key_command`,
`database_counts() -> Mapping[str, int]`,
`expected_single_commit_counts(command) -> Mapping[str, int]`, `table_count(name) -> int`,
`checkpoint_row() -> RowMapping | None`, `checkpoint_date() -> date | None`,
`current_digest() -> bytes | None`, and an injectable `fail_after_stage: CommitStage | None`
fixture. Every table name accepted by test helpers is selected from a fixed whitelist.

- [x] **Step 1: Write failing real-MySQL commit tests**

```python
def test_first_commit_is_atomic_and_replay_is_idempotent(repository, committable_command):
    first = repository.commit(committable_command)
    second = repository.commit(committable_command)
    assert first.disposition is CommitDisposition.COMMITTED
    assert second.disposition is CommitDisposition.ALREADY_COMMITTED
    assert database_counts() == expected_single_commit_counts(committable_command)

def test_noncommittable_attempt_records_findings_only(repository, conflict_command):
    result = repository.commit(conflict_command)
    assert result.disposition is CommitDisposition.REJECTED
    assert table_count("input_version") == table_count("ods_card_order_version") == 0
    assert table_count("ods_card_order_conflict_version") == len(conflict_command.conflict_versions)
    assert table_count("ingestion_row_finding") == len(conflict_command.findings)
    assert checkpoint_row() is None

def test_cross_batch_changed_content_is_conflict_not_current_replacement(
    repository, first_day_command, next_day_changed_same_key_command
):
    first = repository.commit(first_day_command)
    second = repository.commit(next_day_changed_same_key_command)
    assert first.disposition is CommitDisposition.COMMITTED
    assert second.disposition is CommitDisposition.REJECTED
    assert current_digest() == first_day_command.accepted_versions[0].canonical_digest
    assert table_count("ods_card_order_conflict_version") == 1
    assert checkpoint_date() == first_day_command.batch_identity.business_date
```

- [x] **Step 2: Run and observe missing repository**

Run: `python -m pytest tests/integration/mysql/test_input_commit.py -q`
Expected: FAIL because repository is absent.

- [x] **Step 3: Implement ledger and noncommittable transaction**

Create/find the batch, insert the unique attempt, insert typed conflict versions, safe findings and
aggregate counts, mark the attempt rejected, and commit. A repeated run ID/attempt with identical
evidence returns its existing result; inconsistent evidence raises `PersistenceIntegrityError`.

- [x] **Step 4: Implement committable transaction in fixed lock order**

Lock batch then checkpoint. Check existing input version. Before any accepted insert, compare every
candidate-key digest with existing current rows. A different canonical digest converts the entire
attempt to noncommittable, persists the typed conflicting version and safe finding, and makes no
accepted ODS/input/current/checkpoint change. Otherwise insert immutable row versions only after
verifying uniqueness collisions are byte-for-byte equivalent, then insert input version/members,
create unseen pointers or reuse identical ones, record evidence/counts, and commit.

Checkpoint advancement uses maximum-contiguous-date plus CAS revision semantics: same-date replay
is unchanged; an older backfill commits without rollback; a future date across a gap does not jump
the checkpoint; filling the gap recomputes the highest contiguous committed date; concurrent CAS
failure retries the transaction under Task 7 bounds.

- [x] **Step 5: Add zero-row, partial-failure, exact membership, and RAW immutability tests**

Inject failures after each named `CommitStage` and assert every affected table and checkpoint returns to the
pre-transaction state. Commit a zero-row candidate with no members. Verify membership exactly
matches accepted versions, current pointers reference them, and RAW package bytes are unchanged.
Add same-date replay, older backfill, future-gap, gap-fill, and checkpoint-never-decreases tests.

- [x] **Step 6: Run focused integration and static gates**

Run:

```powershell
python -m pytest tests/integration/mysql/test_input_commit.py -q
python -m ruff check src/cardbi/persistence tests/integration/mysql
python -m mypy src/cardbi/persistence
```

Expected: all pass.

- [x] **Step 7: Commit**

```powershell
git add src/cardbi/persistence tests/integration/mysql/test_input_commit.py
git commit -m "feat: commit mysql input versions atomically"
```

### Task 7: Retry Service, Unknown Outcome Recovery, and Concurrency

**Files:**
- Create: `src/cardbi/persistence/service.py`
- Modify: `src/cardbi/persistence/__init__.py`
- Create: `tests/unit/persistence/test_service.py`
- Create: `tests/integration/mysql/test_recovery_and_concurrency.py`
- Modify: `src/cardbi/observability/safe_events.py`

**Interfaces:**
- Consumes: engine factory, repository factory, `InputCommitCommand`, retry settings, clock/sleeper.
- Produces: `InputCommitService.commit(command) -> InputCommitResult`, recovery evidence checks, and safe aggregate commit events.

`tests/unit/persistence/helpers.py` adds `FakeRepository` with typed `outcomes`, `call_count`,
`rollback_count`, and `inspect_evidence`; `FakeSleeper` with `calls`; `command()`;
`deadlock_error()`; `permission_error_with_secret()`; `connection_lost_error()`; and
`committed_result()`. These are complete deterministic fakes, not mocks of SQL behavior.

- [x] **Step 1: Write failing retry decision tests**

```python
def test_deadlock_rolls_back_then_retries_with_bounded_backoff(fake_repository, fake_sleep):
    fake_repository.outcomes = [deadlock_error(), committed_result()]
    result = service(max_attempts=2).commit(command())
    assert result.disposition is CommitDisposition.COMMITTED
    assert fake_repository.rollback_count == 1
    assert fake_sleep.calls == [expected_backoff]

def test_permission_error_is_not_retried(fake_repository, fake_sleep):
    fake_repository.outcomes = [permission_error_with_secret()]
    with pytest.raises(SafePersistenceError) as exc:
        service(max_attempts=3).commit(command())
    assert fake_repository.call_count == 1
    assert "secret" not in str(exc.value)
```

- [x] **Step 2: Run and observe missing service**

Run: `python -m pytest tests/unit/persistence/test_service.py -q`
Expected: FAIL because service is absent.

- [x] **Step 3: Implement bounded retries and safe event emission**

Always close/rollback the failed transaction. Retry only classified transient errors up to the
configured bound with deterministic capped backoff supplied by an injectable sleeper. Emit only
safe aggregate stages and codes; never log exception text or engine URL.

- [x] **Step 4: Implement unknown-outcome recovery**

On classified connection loss during commit, reconnect and call `inspect_commit`. Return
`ALREADY_COMMITTED` only when input version identity, immutable membership, ledger status, current
pointers, and checkpoint all reconcile. If none exist, retry from the start within the bound. Any
partial or contradictory evidence raises a nonretryable integrity error.

- [x] **Step 5: Add real concurrency and recovery tests**

Use two independent MySQL connections and a barrier to commit the same command concurrently;
assert one logical input, exact members, no duplicate current pointers, and one checkpoint state.
Simulate post-commit connection loss and pre-commit rollback loss. Force real lock-wait/deadlock
conditions with bounded fixture transactions and verify whole-transaction rollback before retry.
Also race two adjacent business dates and assert CAS produces the highest contiguous date without
regression or a gap jump.

- [x] **Step 6: Run unit and integration tests and commit**

Run:

```powershell
python -m pytest tests/unit/persistence/test_service.py tests/integration/mysql/test_recovery_and_concurrency.py -q
python -m ruff check src tests
python -m mypy src
```

Expected: all pass.

```powershell
git add src/cardbi/persistence/service.py src/cardbi/persistence/__init__.py src/cardbi/observability/safe_events.py tests/unit/persistence/test_service.py tests/integration/mysql/test_recovery_and_concurrency.py
git commit -m "feat: recover mysql input commits safely"
```

### Task 8: Query Plans, Documentation, and Full Acceptance

**Files:**
- Create: `tests/integration/mysql/test_query_plans.py`
- Modify: `README.md`
- Modify: `docs/依赖说明.md`
- Modify: `docs/contracts/raw-package-v1.md`
- Create: `docs/operations/round-1b-local-mysql.md`

**Interfaces:**
- Consumes: completed Round 1B service and migrated MySQL test database.
- Produces: verified operator workflow and final acceptance evidence.

- [x] **Step 1: Write query-plan and end-to-end acceptance tests**

Load bounded synthetic volume and run `EXPLAIN ANALYZE` for batch identity, candidate-key current
lookup, input membership, attempt history, and checkpoint queries. Assert each plan uses the named
composite/unique index and does not perform an unbounded full scan of the ODS version table.

- [x] **Step 2: Run and observe any plan/index failures**

Run: `python -m pytest tests/integration/mysql/test_query_plans.py -q`
Expected: FAIL if an expected index or bounded query implementation is absent.

- [x] **Step 3: Make only evidence-driven index/query corrections**

Adjust the owning SQLAlchemy table index or repository predicate to satisfy measured plans. Do not
add partitioning, caching, or unrelated indexes.

- [x] **Step 4: Update operator and dependency documentation**

Document safe `.env` creation without values, Compose start/health/stop commands, migration versus
ingestion accounts, migration forward/downgrade procedure, test database reset boundary, volume-
preserving rollback, unknown-commit diagnosis, and confirmation that `docker compose down -v` is
destructive and not part of normal rollback. Update README status to Round 1B and current test count
only after the final run.

- [x] **Step 5: Run the complete acceptance matrix**

```powershell
python -m pytest -q
python -m ruff format --check src tests migrations
python -m ruff check src tests migrations
python -m mypy src
python -m pytest tests/integration/mysql/test_migrations.py -q
$env:CARDBI_DATABASE_ROLE="migration"
$env:CARDBI_DATABASE_NAME="cardbi_dev"
python -m alembic upgrade head
git diff --check
rg -n "REPLACE INTO|ON CONFLICT|RETURNING|JSONB|shell=True" src migrations
rg -n "password|secret|token|authorization|[0-9]{12,19}|\.csv|mysql://" src tests migrations compose.yaml docs README.md
rg -n "smartbi|subprocess|requests|httpx|fastapi|jinja" src/cardbi/persistence tests/integration/mysql
```

The migration pytest command performs the destructive downgrade cycle only through
`alembic_config_for_test()` after proving the URL database is literal `cardbi_test`. The explicit
CLI command upgrades `cardbi_dev` only; no acceptance command downgrades it.

Expected: tests, format, lint, mypy, lock reproducibility, and migrations pass; prohibited-code scans have no production
matches; security scan matches are manually classified as placeholders, documentation, fixed
contract filenames, or explicit synthetic negative tests only; persistence/ integration code has
no SmartBI or external-access path.

- [x] **Step 6: Verify isolation and repository state**

Confirm the pre-existing port-3306 container still has its original ID/state/mounts, only
`cardbi-mysql-84` uses port 3307, `.env` is ignored, no real CSV exists in Git, and the worktree has
only intended files. Stop the CardBI container only if required by the user's requested handoff;
never delete the named volume automatically.

- [x] **Step 7: Commit**

```powershell
git add README.md docs/依赖说明.md docs/contracts/raw-package-v1.md docs/operations/round-1b-local-mysql.md tests/integration/mysql/test_query_plans.py
git commit -m "docs: complete round 1b mysql acceptance"
```

## Final Review and Delivery

- [x] Generate a whole-branch review package from commit `e9e1feb` through `HEAD`.
- [x] Run an independent spec-compliance review against the approved Round 1B design, ADR-0001,
  RAW Package Contract v1, the architecture/data/security references, and this plan.
- [x] Run an independent code-quality/security review focused on SQL injection, privilege scope,
  sensitive-value leakage, Decimal/time/collation behavior, transaction boundaries, concurrency,
  retry classification, unknown outcomes, and accidental changes to other Docker resources.
- [x] Fix every Critical or Important finding through one fresh TDD fix pass, then re-run the full
  acceptance matrix from a clean worktree.
- [x] Report exact test counts, platform skips, migration evidence, query-plan evidence, scan
  classifications, commits, Docker resources created, and the explicit statement that no SmartBI
  request or real transaction CSV was used.
- [x] Preserve the externally managed worktree and CardBI MySQL named volume unless the user
  explicitly authorizes removal.
