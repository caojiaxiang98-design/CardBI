# CardBI Architecture and Code Standards

## Approved first-release stack

- SmartBI CLI + Python subprocess adapter
- Python data processing and SQL
- MySQL 8.4 + InnoDB + `utf8mb4`
- SQLAlchemy 2.x + Alembic + a MySQL driver pinned in the project lockfile
- FastAPI
- Jinja2 + ECharts + minimal JavaScript
- Windows Task Scheduler or Linux Cron
- Independent production MySQL; Docker Compose for CardBI API, worker, scheduler/report renderer

Inject a validated DSN through configuration. Never assume that MySQL is on the application host, inside a container, or at a fixed hostname. Development may use containerized MySQL 8.4; development, test, and production have separate databases and credentials. SmartBI remains a read-only batch source; this is not a real-time decision platform. The first release does not add Kafka, CDC, ClickHouse, Kubernetes, microservices, or online models.

New infrastructure must solve a measured constraint and be approved through an ADR. Do not add a framework because it is fashionable or familiar.

## Repository shape

Follow an existing project structure when it already preserves these boundaries. For a new repository, use:

```text
cardbi/
├── pyproject.toml
├── src/cardbi/
│   ├── config/          # typed settings; no business logic
│   ├── connector/       # SmartBI CLI invocation and result parsing
│   ├── ingestion/       # batches, staging, validation, publishing
│   ├── warehouse/       # RAW/ODS/DWD/DWS/ADS repositories and transforms
│   ├── metrics/         # versioned business definitions and calculations
│   ├── reporting/       # shared report view models and conclusions
│   ├── api/             # FastAPI routes, request/response schemas
│   ├── web/             # Jinja templates, static assets, chart builders
│   ├── security/        # authorization, redaction, export policy, audit
│   └── observability/   # logging, tracing IDs, health and data quality
├── migrations/
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── contract/
│   ├── reconciliation/
│   └── e2e/
└── docs/adr/
```

Keep files cohesive. A route delegates to application/domain services; it does not invoke CLI, build SQL, calculate metrics, and render HTML in one function. Split a file when it owns multiple responsibilities, not merely because of line count.

## Dependency direction

```text
web/api → reporting/application → metrics/domain → repository interfaces
connector/database implementations → repository interfaces
```

- Domain metrics do not import FastAPI, Jinja2, ECharts, subprocess, or database clients.
- Templates do not execute SQL or calculate success rates, totals, FX, buckets, or availability states.
- Routes do not duplicate repository queries or business formulas.
- SQLAlchemy sessions, SQL statements, and database access belong in the repository/query layer. Routes, templates, and chart code must not invoke database clients, perform deduplication, or recompute business metrics.
- Infrastructure errors are translated to typed application errors at boundaries.

## Reuse contract

Define each business metric once with:

- stable metric ID and version;
- business definition and eligible transaction set;
- dimensions/grain;
- filters and unknown handling;
- currency rule and precision;
- implementation and reconciliation fixture.

Dashboards, HTML, PDF, CSV, APIs, and conclusions consume the resulting typed metric/report models. Reuse formulas and semantic results, not arbitrary “utility” dumping grounds.

Shared code must have a clear owner and stable interface. Avoid premature generic abstractions; extract reuse when two consumers share the same business invariant, not merely similar syntax.

## Python and SQL standards

- Target the project-declared Python version; use type hints on public interfaces.
- Validate external data with explicit schemas; reject or quarantine malformed values.
- Business IDs use `VARCHAR`, preserving leading zeros and long identifiers; internal surrogate keys may use `BIGINT UNSIGNED` and never replace source IDs.
- Money uses Python `Decimal` and explicit `DECIMAL(p,s)` or `NUMERIC(p,s)` in MySQL; `NUMERIC` is a synonym for `DECIMAL`. Derive precision, scale, permitted range, and rounding from the source/currency contract, validate before insertion, and enforce applicable database constraints. Preserve the original amount text for audit; reject/quarantine overflow or excess scale rather than relying on implicit rounding or truncation. Never use `FLOAT`/`DOUBLE` for money.
- Store database timestamps in UTC; preserve source-time text, parsed UTC value, and source-timezone confirmation status separately. Use timezone-aware application datetimes and convert for display only using a confirmed business timezone.
- Use `JSON` only for non-core extension metadata. Filter, join, metric, and core transaction fields are ordinary typed columns.
- Use parameterized SQL for values. Dynamic table/column identifiers and sort fields require a server-side whitelist; bound parameters do not secure identifiers. No string-interpolated values or shell command strings.
- Invoke CLI with an argument array and bounded timeout; never `shell=True` for dynamic input.
- Every table uses InnoDB, an explicit primary key, and a deterministic `utf8mb4` collation consistent across environments. Configure strict SQL mode; invalid dates and truncation must fail validation. Select business-key comparison rules deliberately and test case/collation behavior.
- PostgreSQL-specific implementations are prohibited: `ON CONFLICT`, dependencies on `RETURNING`, JSONB operators, array columns, partial indexes, PostgreSQL casts, and PostgreSQL partition syntax must not enter this MySQL project.
- Never use `REPLACE INTO`. Fact tables require staging reconciliation followed by explicit inserts/updates; a generic `INSERT ... ON DUPLICATE KEY UPDATE` must not replace conflict detection. Only a non-fact table with a single unambiguous unique key and reviewed update semantics may use that form.
- Version schema through Alembic; prohibit manual production schema drift. DDL/migrations run separately from data publication in a controlled window. MySQL atomic DDL is not transactional DDL: DDL may implicitly commit and cannot be atomically combined with the DML publication transaction. Test forward migration, compatibility, and a controlled rollback/restore path; destructive changes require backup and explicit approval.
- Public APIs have versioned schemas and consistent error envelopes containing a safe error code and correlation ID.

## Input commit and report publication

Follow the state and lineage contract in [data-governance.md](data-governance.md). Staging validation/deduplication/conflict handling precedes a short explicit DML transaction committing ODS, batch statistics/ledger, and an immutable `input_version`. This commits ingestion only. DWD/DWS/ADS build and validate against fixed input versions outside the publication transaction. A separate short DML transaction switches the report pointer to a complete immutable `snapshot_id`; API, Dashboard, HTML, PDF, and CSV resolve and retain that same snapshot for all reads. Any stage failure keeps the previous published report snapshot available. Never build a report from changing ODS current rows or hold a cross-request transaction to obtain consistency.

## Configuration and dependencies

- Typed settings load from environment or approved secret providers; fail fast when required configuration is absent.
- Commit `.env.example`, never `.env` or credentials.
- Pin direct dependencies and review additions for necessity, maintenance, license, and security.
- Keep environment-specific values outside code and templates.
- Feature flags may gate incomplete modules, but cannot replace data capability states or hide fabricated values.

## HTML, ECharts, PDF, and CSV

- Build a typed `ReportViewModel` per snapshot. The eight chapter components render it.
- Centralize design tokens, formatting, number precision, availability badges, table components, and chart option builders.
- Chart builders transform typed presentation data only; metric calculation remains server-side.
- PDF reuses the same report model and semantic components; pagination-specific layout may differ.
- CSV exports normalized, authorized fields from the same snapshot and filters.
- Empty, unavailable, degraded, and zero states have separate components and tests.
- Preserve accessible headings, table headers, text alternatives, keyboard access, and color contrast.

## Errors and retries

- Fail loudly on contract/schema mismatch; do not silently coerce unknown columns.
- Distinguish source returned zero rows, source failure, parsing failure, validation failure, and publish failure.
- Configure connection-pool size/overflow, pool wait, connection/read/write/statement timeouts, lock-wait limit, and transaction isolation explicitly with environment-level bounds. Budget total connections across all API/worker/renderer processes against MySQL capacity.
- Use short ingestion/publication transactions with a fixed lock acquisition order; online report queries and batch readers must not hold long locks.
- After a deadlock or lock-wait timeout, explicitly roll back the entire transaction before bounded backoff retry with the same batch/version identity. Do not assume lock-wait timeout rolled back all earlier statements.
- If commit outcome is unknown, reconnect and query the batch ledger, `input_version`, report snapshot, and publication pointer before deciding to retry; never blindly re-publish. Resume the first uncommitted stage idempotently.
- Database retries are limited to deadlocks, lock-wait timeouts, and temporary connection failures with bounded attempts/backoff. Schema, contract, permission, authentication, and same-key conflict errors stop immediately.
- Retries operate at institution × date × view granularity and remain idempotent.
- Advance extraction checkpoints only after the ODS/input-version commit is confirmed; a report checkpoint/pointer advances only after complete snapshot validation and confirmed publication. A committed input may await report recovery without changing the previous report.

## Indexes and partitioning

- The first release does not pre-partition tables. Begin with measured composite indexes, such as `(business_date, institution_id)`, `(snapshot_id, metric_id, dimension columns)`, and `(source_resource_id, institution_id, system_trace_no)`; choose order from actual equality/range predicates, selectivity, and sorting needs.
- Verify core queries with `EXPLAIN ANALYZE` at representative data volume before release; it executes the query, so use bounded approved reads in an appropriate environment. Capture plans and latency, and review regressions and slow queries rather than indexing every column.
- Evaluate business-date partitioning only after an explicit capacity or maintenance threshold is reached. All unique keys must include every partition column; verify MySQL 8.4 restrictions, business-key semantics, performance evidence, migration, and rollback before adopting it. Do not weaken deduplication uniqueness simply to permit partitions.

## Performance budgets

- Aggregate query target: P95 ≤ 3 seconds on the agreed data volume.
- Initial dashboard target: useful content ≤ 5 seconds on the internal network.
- Detail endpoints require pagination and bounded date ranges.
- Large exports are asynchronous and quota-controlled.
- Optimize from measured query plans and profiles; do not add caches or new engines speculatively.

## Review checklist

- Does the change preserve module boundaries and dependency direction?
- Is the metric/report logic single-source and reused by every output?
- Are IDs, money, time, and unknown states typed correctly?
- Is the API/schema backward-compatible or migrated explicitly?
- Are errors, retries, and rollback observable and bounded?
- Are tests located at the lowest useful level plus one integration boundary?
