# CardBI Round 1B MySQL Input Commit Design

**Date:** 2026-09-22  
**Status:** Approved 2026-09-22; amended after independent plan review
**Source scope:** `刷卡交易订单2` / `card_order2.v1`

## 1. Objective

Round 1B persists the deterministic Round 1A ingestion result into MySQL 8.4 as an auditable,
idempotent input commit. It establishes the durable ODS, batch ledger, immutable row-version, and
input-version boundaries needed by the managed SmartBI adapter and later fixed-input warehouse
builds.

Round 1B does not invoke SmartBI, decode source GBK/GB18030 exports, build DWD/DWS/ADS, calculate
business metrics, publish report snapshots, expose APIs, or render pages. Those remain Rounds 2–5.

## 2. Approved environment boundary

Local development uses a dedicated Docker Compose MySQL service:

- image: `mysql:8.4`;
- container: `cardbi-mysql-84`;
- host binding: `127.0.0.1:3307` only;
- network: a CardBI-only Compose network;
- storage: a CardBI-only named volume;
- databases: `cardbi_dev` and `cardbi_test`;
- accounts: `cardbi_migration`, `cardbi_ingestion`, and `cardbi_test`.

The service must not reuse, inspect, stop, or modify another project's container, network, volume,
database, or port. The test account may rebuild only CardBI objects in `cardbi_test`.

Local Docker may run without TLS because it binds only to loopback. Configuration must represent
TLS mode explicitly, reject a production profile without certificate verification, and support an
independent production MySQL host. Production location, hostname, and credentials are never
hard-coded or assumed to be co-located with CardBI.

Compose files contain environment-variable names and safe defaults only. Passwords and DSNs live
in an ignored local `.env` or approved secret provider. `.env.example` contains placeholders,
never generated credentials.

## 3. Dependencies and module boundary

Round 1B adds pinned direct dependencies for:

- SQLAlchemy 2.x;
- Alembic;
- one maintained MySQL driver compatible with Python 3.14 and MySQL 8.4.

Database code lives under a repository/infrastructure boundary and depends on the immutable Round
1A models. Round 1A parsing, validation, classification, and candidate identity remain independent
of SQLAlchemy and MySQL. No ORM model crosses into metrics, reports, templates, or public APIs.

Configuration adds separately validated migration, ingestion, and test DSNs plus pool, connection,
statement, and lock-wait limits. Error text and logs must never expose a DSN, password, server path,
raw row, card value, authorization value, merchant value, order value, or trace value.

## 4. Persistence model

All tables use InnoDB, explicit primary keys, `utf8mb4`, one deterministic binary-aware collation
chosen for source identifiers, and UTC database timestamps. Source identifiers use `VARCHAR` and
preserve leading zeros. Money uses `DECIMAL(65,2)`. Before a result can become a persistence
candidate, parsing rejects values with more than 63 integer digits and increments the parser-rule
version. MySQL implicit truncation or rounding is prohibited; candidates produced under the prior
unbounded money rule must be re-derived from the same immutable RAW evidence.

### 4.1 Batch and execution ledger

`ingestion_batch` identifies one:

```text
source_resource_id × institution_id × business_date
```

It stores only stable identity and aggregate lifecycle state. `ingestion_attempt` records each run,
attempt number, safe stage/status, start/end timestamps, RAW hash/size, source and rule versions,
aggregate counts, safe error code, and the committed input version when one exists. A retry creates
a new attempt and never overwrites prior evidence.

### 4.2 Immutable row versions and current pointer

`ods_card_order_version` stores immutable, typed accepted row versions. Its deterministic identity
binds the source-local candidate key and canonical row digest. Analytical fields are ordinary typed
columns, not an opaque JSON payload. Original approved text needed for audit is retained only where
the source contract requires it; prohibited PAN is never persisted.

Each row version records its source resource, first-observed batch and run, RAW hash, observed time,
committed time, and later input-version membership. Membership supplies complete many-to-many
lineage when an immutable row version is reused by subsequent inputs.

`ods_card_order_current` maps one source-local candidate key to one immutable row version. It does
not duplicate fact content. A same-key content conflict without a reliable source update ordering
rule never changes this pointer.

`ods_card_order_conflict_version` stores typed, privacy-minimized analytical fields for an in-batch
or cross-batch conflicting version together with source batch/run/RAW lineage and digests. It is
not a normal ODS fact and cannot become an input-version member or current pointer until a
separately approved source-ordering rule resolves the conflict.

### 4.3 Safe row findings

`ingestion_row_finding` records duplicate, conflict, and quarantined evidence using attempt ID, CSV
row number, classification, safe issue code, canonical digest when available, and a deterministic
non-reversible candidate-key digest when available. It does not copy the raw row, local path,
`authorization_code`, PAN, masked card value, merchant/order text, or trace number.

The immutable RAW package remains the detailed evidence source. The database finding is sufficient
to locate and classify evidence without making sensitive values ordinary operational data.

### 4.4 Input versions and membership

`input_version` persists the Round 1A candidate identity, batch identity, RAW hash, schema/parser/
dedup rule versions, accepted-content digest, aggregate counts, commit timestamp, and source run.

`input_version_member` binds an input version to every included immutable accepted row version.
Membership is immutable. A later warehouse snapshot must consume this fixed manifest rather than
resolve mutable ODS-current rows during a build.

### 4.5 Extraction checkpoint

`ingestion_checkpoint` records the maximum contiguous confirmed business date per source and
institution plus a compare-and-swap revision. Same-date replay is idempotent; an older historical
backfill may commit an input version but never moves the checkpoint backward; a future date with a
gap commits its input but does not jump the contiguous checkpoint across missing dates. Concurrent
advances use the revision and fixed lock order. Round 1B defines no report checkpoint or snapshot
pointer.

## 5. Commit behavior

### 5.1 Noncommittable result

A rejected, conflicted, or quarantined batch persists its attempt, aggregate counts, safe row
findings, and typed privacy-minimized conflicting versions in a short transaction. It creates no
`input_version`, writes no normal accepted ODS fact, changes no current pointer, and advances no
checkpoint.

### 5.2 Committable result

For a committable Round 1A result, one explicit short DML transaction:

1. locks the relevant batch/checkpoint in a fixed order;
2. checks whether the deterministic `input_version_id` is already committed;
3. compares every candidate key with the existing current pointer and persists a typed conflict
   version if a different canonical digest already exists;
4. inserts missing immutable accepted row versions;
5. inserts the input version and immutable membership;
6. creates current pointers only for unseen keys or reuses identical current versions;
7. records duplicate evidence and aggregate batch statistics;
8. marks the attempt and batch as ODS committed;
9. advances the contiguous checkpoint with compare-and-swap semantics;
10. commits.

The transaction does not run DDL, build warehouse layers, calculate metrics, or publish a report.

## 6. Idempotency, concurrency, and recovery

`REPLACE INTO` is forbidden. Generic `INSERT ... ON DUPLICATE KEY UPDATE` must not select fact
winners or hide conflicts. Database uniqueness supports detection; application/repository logic
must verify the existing immutable values before treating a duplicate as success.

Replaying the same RAW package under the same rules returns the already committed input version
after reconciling RAW hash, versions, counts, content digest, and membership. Any mismatch for the
same identity is an integrity failure.

The repository uses deterministic lock order and bounded transactions. Only deadlock, lock-wait
timeout, and classified temporary connection failures are retryable. Every retry follows a full
rollback and bounded backoff. Authentication, authorization, schema, contract, integrity, and
business-conflict failures stop immediately.

If commit outcome is unknown, the worker reconnects and queries the attempt ledger, input version,
membership, checkpoint, and current pointers before deciding whether work remains. It never blindly
repeats a commit.

## 7. Migrations and privileges

Alembic owns all schema changes. The migration account performs DDL in a controlled step separate
from ingestion. The ingestion account receives only the table-level DML needed for Round 1B and no
general DDL or administrative privileges. The test account is restricted to `cardbi_test`.

Database and account names are fixed constants, not environment-provided SQL identifiers. The
initialization script accepts only generated passwords from a conservative URL-safe alphabet and
passes them through a safe provisioning interface instead of concatenating unchecked environment
text into SQL. Negative tests cover quotes, delimiters, control characters, and extra statements.

The initial migration must support forward migration on an empty MySQL 8.4 database and a tested
controlled downgrade/restore path. Destructive future migrations require explicit approval and
backup evidence. Migration tests verify engine, charset/collation, keys, constraints, indexes, and
forbidden PostgreSQL constructs.

Initial indexes support the batch identity, source-local candidate key, input membership, attempt
lookup, and checkpoint lookup. Round 1B records bounded `EXPLAIN ANALYZE` evidence for core lookup
queries but does not introduce partitioning.

## 8. Security and observability

Structured events expose only run ID, safe source/institution aliases, business date, safe stage,
duration, aggregate counts, input-version identifier, and safe error code. Database exceptions are
translated at the repository boundary and tested for redaction.

The local service binds to loopback. No root credential is used by application code. Initialization
credentials are used only to create databases/accounts/grants and are not logged. Repository and
CI secret scans cover Compose, environment examples, migration files, tests, and captured outputs.

## 9. Testing and acceptance

Unit tests cover mapping, deterministic identities, retry classification, redaction, and state
transitions. Contract tests cover Round 1A-to-repository interfaces and exact database mapping.

Integration tests run against the dedicated real MySQL 8.4 `cardbi_test` database with production-
matching InnoDB, strict SQL mode, charset/collation, and isolation. SQLite and mocks do not replace
this evidence. Tests cover:

- forward migration and controlled downgrade/restore;
- exact string ID, Unicode, UTC/source time, and Decimal behavior;
- valid zero-row input commit;
- first commit and identical replay;
- same-key identical rows and immutable version reuse;
- in-batch and cross-batch typed conflict versions plus safe findings without accepted ODS/current/
  input/checkpoint changes;
- partial-DML rollback;
- deadlock/lock-wait whole-transaction retry behavior;
- simulated unknown commit outcome and ledger-based recovery;
- concurrent replay of the same input version;
- least-privilege negative checks;
- migration DDL separation from ingestion transactions;
- core query plans at representative synthetic volume;
- unchanged RAW package bytes before and after persistence.

Acceptance requires all pytest, Ruff format/lint, strict mypy, migration, MySQL integration,
security scan, and `git diff --check` gates to pass. The report must state exact counts and confirm
that Round 1B made no SmartBI request and used no real transaction CSV.

## 10. Compatibility, rollout, and rollback

Round 1B extends the existing offline pipeline through a repository service. It adds a versioned
Round 1A parser-boundary amendment for the MySQL `DECIMAL(65,2)` maximum and therefore produces a
new candidate identity for the same RAW evidence under the new parser rule. Database schema and
persistence interfaces are versioned.

The Round 1A immutable `ClassificationResult` is also extended with a `repr=False` tuple containing
every successfully parsed typed record, including accepted, duplicate, and conflicting rows, sorted
by row number. `ClassifiedRow.row_number` is the stable association to its classification. Row
issues remain safe metadata only. This is an additive persistence surface: it avoids rereading RAW
or duplicating parser logic and lets Round 1B retain every typed conflict version without exposing
sensitive values through representations or errors.

Local rollout creates only the approved CardBI Compose resources after verifying the selected host
port, container, network, and volume names are unused. Rollback stops the CardBI service without
removing the named volume. Schema downgrade or data deletion is never performed automatically.

If Round 1B application code is rolled back, committed immutable input versions and RAW evidence
remain intact. A later compatible version may resume from the ledger and checkpoint.

## 11. Follow-on sequence

After Round 1B acceptance, work continues in the approved order:

1. Round 2 managed SmartBI adapter and RAW delivery;
2. Round 3 one-time P0 validation for 2026-08-01 through 2026-08-07, two institutions, 14 units;
3. Round 4 fixed-input DWD/DWS/ADS, versioned metrics, reconciliation, and snapshot publication;
4. Round 5 FastAPI, four product pages, and shared HTML/PDF/CSV report models;
5. Round 6 authorization, bounded exports, deployment, backup/recovery, and operations.

The P0 validation is never rerun merely to obtain a preferred result. A mismatch is analyzed and
reported without changing rules or fixtures to force agreement.
