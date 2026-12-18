# CardBI Security, Testing, and Operations

## Data classification and minimization

Treat transaction records, masked PAN, authorization data, merchant data, exports, and CLI files as sensitive. Store only fields required for approved analytics.

- Never ingest or retain full PAN, CVV, magnetic-stripe data, passwords, session cookies, or secret keys in analytical tables.
- If an upstream file unexpectedly contains prohibited fields, quarantine access, stop publication, and report the contract violation.
- Keep masked PAN/card tokens out of leadership views and ordinary logs.
- Define retention for RAW files, databases, backups, exports, audit events, and temporary files. Deletion must include replicas and expired export artifacts.

## Secrets and commands

- Runtime environment or approved secret manager supplies credentials; commit only `.env.example`.
- Use a dedicated least-privilege read-only SmartBI account.
- Never log complete CLI commands when arguments may contain account keys, credentials, sensitive paths, or query data.
- Logs contain `run_id`, safe source aliases, safe error codes, durations, and counts. Redact connection strings, tokens, paths, card values, and authorization codes.
- Enable repository and CI secret scanning. Rotate any secret that reaches source control or logs.

## MySQL access and transport

Use separate least-privilege database accounts with schema/table grants matched to responsibilities:

| Account | Allowed responsibility | Boundary |
|---|---|---|
| migration | Alembic DDL/schema changes during controlled deployments | Never the routine application account |
| ingestion | Required staging, ODS/history/conflict/quarantine, ledger, derived-build and snapshot-publication DML | No general DDL or administrative privileges; grant only owned tables/actions |
| api-read | Read published models and authorized detail | No writes; service queries enforce published snapshot and row/data authorization |
| operations | Approved backup, restore, monitoring, and maintenance | Never used for routine API/worker execution |

Use TLS/transport encryption and validate the server certificate/identity. Inject DSNs and credentials from the runtime or approved secret provider; rotate credentials and redact DSNs, passwords, complete CLI commands, full file paths, PAN, tokens, and authorization codes from logs and errors. Test driver/pool exceptions for leakage.

Production MySQL is independent of the Docker Compose application. Restrict database network access to CardBI service networks and approved management channels; no direct public exposure. Separate development/test/production databases and credentials. Database location comes from validated configuration, never a co-location, container, or fixed-hostname assumption.

## Authorization and exports

Minimum roles:

- leadership viewer: aggregate dashboards/reports only;
- analyst: approved drill-down and masked bounded exports;
- administrator: jobs, mappings, users, permissions, and operational recovery.

Enforce authorization server-side, including row/data scope. Every export has authenticated actor, purpose/context, filters, snapshot, field policy, row limit, status, expiry, and audit record.

- Default exports are masked and bounded by date/rows.
- Large exports run asynchronously with quotas and expiring artifacts.
- Never offer unrestricted “download all.”
- Unauthorized and over-limit requests fail closed and are auditable.

## Development method

**REQUIRED SUB-SKILL:** Use superpowers:test-driven-development for features, fixes, refactors, and behavior changes.

Write the smallest failing test first, observe the expected failure, implement minimally, then refactor with all tests green. Generated code or temporary probes are not production until covered by the appropriate gates.

## Test portfolio

| Test | Required evidence |
|---|---|
| Unit | Metrics, rounding, availability states, mappings, retry decisions, redaction |
| Data-quality | Duplicate/null keys, conflict versions, enum drift, date/organization coverage, malformed money |
| Contract | CLI JSON/CSV schema, API request/response, report view model, database mapping |
| Integration | Real MySQL 8.4 with production-matching InnoDB, strict SQL mode, `utf8mb4`/collation, isolation, and driver; CLI adapter, repositories, two-stage publication, auth/export policy |
| Reconciliation | Fixed fixtures produce expected counts and per-currency amounts; raw→ODS→DWD identities |
| Report consistency | API/Dashboard/HTML/PDF/CSV share immutable snapshot, metric values, filters, availability; historical snapshots reproduce results after later inputs/mappings/metrics change |
| E2E | Role access, filters, empty/degraded/unavailable/zero UI, export audit and expiry |
| Visual/accessibility | Target chapter structure, critical layouts, contrast, headings, keyboard/table semantics |
| MySQL types | Exact amount precision/scale, rounding/range rejection, ID leading zeros, Unicode/collation, UTC/source timezone, invalid dates and strict-mode failures |
| Transaction recovery | Rollback after partial DML, deadlock/lock-timeout whole-transaction rollback and bounded retry; unknown commit resolved from ledger/input version/snapshot/pointer before rerun |
| Publication failures | Interrupt ODS commit, DWD/DWS/ADS build, validation, and pointer switch; previous snapshot stays readable, checkpoints obey their stages, reruns never duplicate publication |
| Migration | Alembic forward execution, compatibility, controlled rollback/restore on representative MySQL 8.4 schema/data; DDL separate from publication DML |
| Query plans/performance | Composite indexes and `EXPLAIN ANALYZE` at target volume; bounded pool/connections, slow queries, report/ingestion concurrency |
| Backup/restore | Full backup plus binlog recovery drill, restored RAW/version/snapshot lineage, measured RPO/RTO and historical report reproduction |

Tests never use production secrets or real card data. Synthetic fixtures preserve format and edge cases without reproducing sensitive values.

SQLite or mocked repositories do not replace MySQL 8.4 integration evidence. Reconciliation fixtures preserve the known SwiftPass `14,052 → 8,921` and AUB `37,069 → 23,220` results, alongside same-batch reruns, duplicate rows, same-key conflicts, null-key quarantine, schema drift, and interruption recovery. Test that facts cannot bypass conflict handling through generic upserts and that DDL cannot enter data publication paths.

## Mandatory gates

Before merge or delivery run the project-defined formatter, linter, type checker, unit/integration tests, migration checks, security/secret scan, and relevant reconciliation/report tests. Report exact commands and results.

No claim of completion is valid when:

- tests were not observed passing;
- reconciliation uses raw CLI rows instead of the published deduplicated snapshot;
- a report output was not checked after metric/view-model changes;
- migration/rollback was not tested for schema changes;
- security-sensitive changes lack negative authorization/redaction tests.

## Observability

Use structured logs and correlation IDs across batch, API, report, and export work.

Monitor:

- last successful extraction, ODS/input-version commit, and report publication per source/institution/date;
- duration, attempts, timeouts, source errors and checkpoint age;
- raw/parsed/deduplicated/conflict/quarantined/published counts;
- completeness, enum drift, reconciliation failures and missing currencies;
- API latency/error rate, report/export duration and failures;
- unauthorized access/export attempts and redaction failures.
- MySQL table/database capacity, disk usage, connection/pool utilization and saturation, slow-query frequency/latency, lock waits, deadlocks, backup/binlog health, and replication lag if replication is enabled.

Alerts must name the affected batch/input version/snapshot and recommended action. “Empty data” and “job failed” are different states. Configure slow-query thresholds and retention; protect and redact database diagnostic logs as sensitive data, and investigate regressions using bounded query plans.

## Recovery and deployment

- Follow [data-governance.md](data-governance.md): staging validation/deduplication precedes a short ODS/input-version DML commit; complete fixed-input DWD/DWS/ADS construction and validation precede a separate short snapshot-pointer switch. Any failure leaves the previous report snapshot active.
- Retry only the failed source × institution × date unit.
- Explicitly roll back the entire transaction after deadlocks/lock waits, then retry only eligible transient failures with bounded attempts/backoff. Unknown commit recovery first checks ledger, input version, snapshot, and pointer; do not blind-retry a commit. Preserve confirmed input commits when later report builds fail.
- Preserve or archive enough RAW evidence to replay a published result under the approved retention policy.
- Database migrations have tested backup, controlled rollback/restore, and MySQL 8.4 compatibility plans; execute Alembic in a controlled window separately from publication transactions. Atomic DDL does not make a DDL+DML transaction atomic.
- Before deployment, define full-backup and binlog/PITR strategy, RPO/RTO, retention, backup encryption, an independent failure-domain/off-site copy, and recovery accounts/environment. Protect binlogs and backups with least privilege and matching retention controls.
- Regularly restore backups/binlogs into an isolated recovery environment, measure achieved RPO/RTO, reconcile RAW manifests and immutable input/snapshot dependencies, and retain drill evidence. A successful backup job alone does not prove recoverability.
- Deploy first to a non-production environment with representative synthetic/approved data, then perform a controlled rollout.
- Maintain runbooks for source authentication failure, schema drift, delayed/missing batch, reconciliation failure, export incident, secret exposure, and rollback.

## Deadline-pressure rules

When time is short, reduce scope in this order:

1. keep unsupported chapters unavailable;
2. disable drill-down/export before weakening authorization;
3. reduce institutions/date ranges before skipping validation;
4. delay optional dimensions before inventing mappings;
5. ship aggregate read-only reporting before operational actions.

Never reduce correctness by accepting fake production values, raw-row KPIs, 1:1 FX, unbounded exports, missing audit, non-idempotent ingestion, or untested schema changes.

## Review checklist

- No secrets or prohibited card data in source, logs, fixtures, artifacts, or exports.
- Authorization is server-side and negative paths are tested.
- Every published result identifies source batches, immutable input versions, snapshot, coverage, and metric version.
- Failure, retry, rollback, and late-data behavior are explicit and tested.
- Dashboard, HTML, PDF, CSV, and conclusions reconcile to the same snapshot.
- Operational docs and alerts tell an on-call user what to do next.
