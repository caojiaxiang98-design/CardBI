# Round 2 Managed SmartBI Adapter Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Produce complete, immutable RAW Package Contract v1 packages from one managed SmartBI CLI query per source-resource × institution × business-date unit without depending on a developer workstation or personal CLI session.

**Architecture:** `SmartBiCliExtractor` implements the existing neutral `SourceExtractor` protocol and delegates command construction, subprocess execution, source-byte conversion, package publication, ledger/checkpoint handling, and safe observability to focused modules. The adapter receives all credentials and paths from validated process configuration, invokes the CLI with an argument vector and an isolated temporary configuration directory, preserves the exact source export before creating canonical UTF-8 `data.csv`, and atomically publishes `COMPLETE` only after the package verifies. Development and acceptance tests use a deterministic fake CLI; Round 2 makes no real SmartBI data request.

**Tech Stack:** Python 3.14 standard library, Pydantic 2.13.5, SQLAlchemy 2.0.54, PyMySQL 1.2.3, MySQL 8.4, pytest 9.1.1, mypy 1.19.1, Ruff 0.15.6, Windows PowerShell/Task Scheduler deployment scripts.

**Spec:** `docs/CardBI-数据源稳定化与可信发布架构方案.md`; encoding boundary amendment in `docs/superpowers/specs/2026-09-22-round-1a-offline-ingestion-core-design.md`; RAW wire contract in `docs/contracts/raw-package-v1.md`; security and data rules in `.agents/skills/cardbi-development/references/`.

## Global Constraints

- The logical unit is exactly `source_resource_id × institution_id × business_date`; start date must equal end date and institution must be singular.
- The primary resource is `Iff80808101836a1f6a1fe2e5018383a6702c4dc0` (`刷卡交易订单2`); never put `--limit` in a production command.
- A successful package requires `CLI returned rows == CLI total rows == canonical CSV parsed rows`; incomplete output is never published.
- Preserve exact source bytes and their SHA-256 evidence; explicitly decode the observed SmartBI export as GB18030 and encode contract `data.csv` as UTF-8. Do not guess or fall back to another encoding.
- Build subprocess commands as an argument vector with `shell=False`; never log the full command, credentials, temporary paths, raw CLI output, PAN, authorization code, or transaction identifiers.
- Production configuration comes only from process environment or an approved secret provider. Never read `<personal-cli-config-dir>/config.json` (the `.smartbiaic` directory under the personal profile) or another personal profile.
- Create an isolated per-attempt temporary CLI home/config from environment-supplied values and delete it on success, failure, timeout, and cancellation.
- `COMPLETE` is the final package file. Publish by same-volume atomic rename from an attempt staging directory into a never-overwritten immutable run directory.
- A confirmed complete/acknowledged unit is never queried again. Unknown outcomes are resolved from the package, ledger, and checkpoint before considering a retry.
- Retry only classified transient source/network/timeout failures with bounded attempts; authentication, permission, schema, encoding, completeness, and contract failures stop immediately.
- P0 real capability validation is Round 3. Round 2 uses synthetic fixtures and a fake CLI and must not issue a real extraction request.
- `.idea/`, `.env`, real CSV exports, credentials, CLI profile files, and temporary output are never committed.

## Review Focus

- A CLI process that writes a valid CSV but exits nonzero must fail without publishing and must remove temporary credentials.
- GB18030 bytes containing characters outside GBK must round-trip into UTF-8 while the exact source artifact and digest remain unchanged.
- A timeout followed by late process/file activity must not allow `COMPLETE` or overwrite an immutable package.
- A crash after atomic package publication but before checkpoint update must recover from package evidence without querying SmartBI again.
- Two workers racing for the same logical unit must allow one source query and return the same completed package/checkpoint outcome to the loser.

---

## File Structure

```text
src/cardbi/connector/
├── models.py                 # extend neutral extraction result and safe failure contract
├── source_extractor.py       # unchanged stable protocol
└── smartbi/
    ├── __init__.py           # approved public adapter surface
    ├── settings.py           # environment-only managed-node configuration
    ├── command.py            # validated one-day/single-institution argv construction
    ├── credentials.py        # isolated temporary CLI profile lifecycle
    ├── runner.py             # bounded shell-free subprocess execution
    ├── result.py             # strict CLI JSON/status/count parsing and error classification
    ├── encoding.py           # GB18030 source evidence to canonical UTF-8 conversion
    ├── package.py            # immutable RAW v1 package construction and atomic publication
    ├── ledger.py             # MySQL unit lease, attempts, checkpoint, and recovery repository
    ├── service.py            # SmartBiCliExtractor orchestration and bounded retry decisions
    └── events.py             # allowlist-only extraction/health events
migrations/versions/20260923_01_smartbi_extraction_ledger.py
ops/smartbi/
├── invoke-cardbi-extraction.ps1
├── install-cardbi-extraction-task.ps1
└── cardbi-extraction.env.example
tests/unit/connector/smartbi/     # focused unit tests and deterministic fake process cases
tests/contract/                   # adapter-to-RAW and SourceExtractor compatibility tests
tests/integration/mysql/          # real MySQL lease/checkpoint/recovery tests
tests/integration/smartbi/        # fake CLI end-to-end adapter tests; never real SmartBI
docs/operations/round-2-smartbi-collector.md
```

### Task 1: Managed-node Settings and Neutral Result Contract

**Files:**
- Modify: `src/cardbi/connector/models.py`
- Create: `src/cardbi/connector/smartbi/__init__.py`
- Create: `src/cardbi/connector/smartbi/settings.py`
- Modify: `.env.example`
- Test: `tests/unit/connector/smartbi/test_settings.py`
- Test: `tests/unit/test_source_extractor.py`

**Interfaces:**
- Consumes: existing `BatchIdentity`, `ExtractionRequest`, `ExtractionResult`, and `SourceExtractor`.
- Produces: `SmartBiSettings.from_env() -> SmartBiSettings`, `SmartBiSecret.from_env() -> SmartBiSecret`, and backward-compatible result metadata needed by the adapter.

- [x] **Step 1: Write failing settings and redaction tests**

  Cover absolute managed paths, distinct staging/archive/temp roots, fixed `Asia/Shanghai`, positive timeout/retry/lease limits, executable resolution, node ID, exact source encoding `gb18030`, missing secrets, path overlap, personal-profile paths, frozen values, and `repr`/exception redaction. Verify settings do not inspect a user-home CLI config.

- [x] **Step 2: Run the focused tests and observe missing SmartBI settings**

  Run: `python -m pytest tests/unit/connector/smartbi/test_settings.py tests/unit/test_source_extractor.py -q`

  Expected: FAIL because `cardbi.connector.smartbi.settings` and the extended safe metadata do not exist.

- [x] **Step 3: Implement strict environment-only settings**

  Use separate immutable public settings and secret values. Require `CARDBI_SMARTBI_EXECUTABLE`, `CARDBI_SMARTBI_RAW_ROOT`, `CARDBI_SMARTBI_STAGING_ROOT`, `CARDBI_SMARTBI_TEMP_ROOT`, `CARDBI_SMARTBI_NODE_ID`, `CARDBI_SMARTBI_TIMEOUT_SECONDS`, `CARDBI_SMARTBI_MAX_ATTEMPTS`, `CARDBI_SMARTBI_LEASE_SECONDS`, `CARDBI_SMARTBI_USERNAME`, and `CARDBI_SMARTBI_PASSWORD`. Reject roots that overlap or resolve inside a personal `.smartbiaic` directory. Do not persist secret values in the settings object representation.

- [x] **Step 4: Extend neutral result metadata without coupling to ingestion**

  Add immutable optional fields for `attempts_used`, `source_tool_version`, and `source_tool_expires_at` with strict UTC/type/state invariants. Preserve every existing constructor through defaults and keep `cardbi.connector` free of `cardbi.ingestion` imports.

- [x] **Step 5: Run unit, lint, and type gates**

  Run: `python -m pytest tests/unit/connector/smartbi/test_settings.py tests/unit/test_source_extractor.py -q`

  Run: `python -m ruff check src/cardbi/connector tests/unit/connector tests/unit/test_source_extractor.py`

  Run: `python -m mypy src/cardbi/connector`

- [x] **Step 6: Commit**

  ```powershell
  git add .env.example src/cardbi/connector tests/unit/connector tests/unit/test_source_extractor.py
  git commit -m "feat: add managed SmartBI adapter settings"
  ```

### Task 2: Exact Scope and Safe Command Construction

**Files:**
- Create: `src/cardbi/connector/smartbi/command.py`
- Test: `tests/unit/connector/smartbi/test_command.py`

**Interfaces:**
- Consumes: `ExtractionRequest` and `SmartBiSettings`.
- Produces: frozen `SmartBiCommand(argv: tuple[str, ...], safe_identity: SmartBiCommandIdentity)` and `build_card_order2_command(request, settings, output_path, cli_home) -> SmartBiCommand`.

- [x] **Step 1: Write failing command contract tests**

  Assert an argv tuple, `shell=False` compatibility, exact resource ID, exact institution mapping, identical start/end date in `YYYY-MM-DD`, explicit output path and isolated CLI home, no `--limit`, no multi-institution syntax, no credentials in argv, and rejection of unknown parameters, a mismatched date, shell metacharacters, control characters, or a resource alias not in the approved registry.

- [x] **Step 2: Run and observe the missing command builder**

  Run: `python -m pytest tests/unit/connector/smartbi/test_command.py -q`

  Expected: FAIL on missing imports.

- [x] **Step 3: Implement a closed source registry and argv builder**

  Define `card_order2.v1` with the approved resource ID and CLI parameter names. Derive institution and date from `BatchIdentity`, not arbitrary `source_parameters`. Allow only documented non-secret source parameters and compare requested controls against the identity. The safe identity may expose aliases and dates but never the executable path, output path, profile path, or raw argv.

- [x] **Step 4: Add property-style hostile-string cases**

  Parameterize whitespace, quotes, pipes, redirection, newlines, wildcard characters, drive-relative paths, Unicode IDs, leading zeros, and excessively long values. Valid identifiers remain separate argv elements; invalid controls fail before any process call.

- [x] **Step 5: Run focused and static gates**

  Run: `python -m pytest tests/unit/connector/smartbi/test_command.py -q`

  Run: `python -m ruff check src/cardbi/connector/smartbi/command.py tests/unit/connector/smartbi/test_command.py`

  Run: `python -m mypy src/cardbi/connector/smartbi/command.py`

- [x] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/command.py tests/unit/connector/smartbi/test_command.py
  git commit -m "feat: build scoped SmartBI CLI commands"
  ```

### Task 3: Temporary Credentials and Shell-free Process Runner

**Files:**
- Create: `src/cardbi/connector/smartbi/credentials.py`
- Create: `src/cardbi/connector/smartbi/runner.py`
- Test: `tests/unit/connector/smartbi/test_credentials.py`
- Test: `tests/unit/connector/smartbi/test_runner.py`

**Interfaces:**
- Consumes: `SmartBiSecret`, `SmartBiCommand`, timeout settings, and an injected clock/process launcher.
- Produces: `temporary_cli_home(...)` context manager and `SmartBiProcessRunner.run(command, timeout) -> ProcessOutcome` containing bounded stdout/stderr bytes, exit code, start/finish UTC times, timeout flag, and output-file observation.

- [x] **Step 1: Write failing credential-lifecycle tests**

  Verify a new per-attempt directory, restrictive file permissions where Windows supports them, exact JSON generation expected by the CLI, no inherited personal profile, cleanup on success/exception/timeout/keyboard interruption, and errors/repr/events that cannot reveal username, password, or paths.

- [x] **Step 2: Write failing runner tests**

  Use an injected fake launcher to require list argv, `shell=False`, explicit environment, isolated working directory, no inherited credential variables, bounded capture, process-tree termination on timeout, classified launch/not-found/timeout/nonzero outcomes, and no output publication by the runner.

- [x] **Step 3: Run and observe missing lifecycle and runner modules**

  Run: `python -m pytest tests/unit/connector/smartbi/test_credentials.py tests/unit/connector/smartbi/test_runner.py -q`

- [x] **Step 4: Implement cleanup-first temporary credential handling**

  Create the profile only inside the configured temp root using `tempfile.TemporaryDirectory`; pass its location explicitly to the CLI environment. Remove secret-bearing files in the context manager's `finally` block and return only safe error codes.

- [x] **Step 5: Implement the process runner**

  Use `subprocess.Popen` without a shell, a fresh process group on Windows, bounded communication, timeout termination followed by kill, and maximum diagnostic byte limits. Do not decode or include source rows in an exception.

- [x] **Step 6: Run focused, security, and static gates**

  Run: `python -m pytest tests/unit/connector/smartbi/test_credentials.py tests/unit/connector/smartbi/test_runner.py -q`

  Run: `rg -n "shell\s*=\s*True|USERPROFILE|\.smartbiaic|print\(|logger\..*argv|password" src/cardbi/connector/smartbi`

  Expected: only guarded rejection/constants/tests; no shell invocation, personal profile read, or secret logging.

- [x] **Step 7: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/credentials.py src/cardbi/connector/smartbi/runner.py tests/unit/connector/smartbi/test_credentials.py tests/unit/connector/smartbi/test_runner.py
  git commit -m "feat: run SmartBI CLI with isolated credentials"
  ```

### Task 4: CLI Result Contract, Tool Health, and Failure Classification

**Files:**
- Create: `src/cardbi/connector/smartbi/result.py`
- Test: `tests/unit/connector/smartbi/test_result.py`

**Interfaces:**
- Consumes: bounded process output and expected batch identity.
- Produces: `SmartBiCliResult`, `SmartBiToolHealth`, and `classify_process_outcome(...) -> ParsedOutcome | SafeExtractionFailure`.

- [x] **Step 1: Write failing strict parser tests**

  Cover valid success/zero-row JSON; strict integer `rowCount` and `totalRows`; equality requirement; tool version and UTC expiry; expired/missing expiry; malformed/truncated/oversized JSON; unknown fields; contradictory exit status; missing output file; authentication, permission, timeout, source unavailable, schema, and unclassified errors. Assert sensitive CLI text never appears in returned errors.

- [x] **Step 2: Run and observe missing parser**

  Run: `python -m pytest tests/unit/connector/smartbi/test_result.py -q`

- [x] **Step 3: Implement allowlist parsing and health policy**

  Parse only the expected JSON envelope from bounded bytes. Require supported CLI identity/version, nonexpired credential/tool status, and exact row-count controls. Map known signatures internally to stable uppercase safe codes; unknown text becomes `SMARTBI_UNCLASSIFIED_FAILURE` without echoing source content.

- [x] **Step 4: Implement retry classification**

  Mark only source-unavailable, connection-reset, and recognized transient timeout outcomes retryable. Authentication, permission, version/expiry, schema, encoding, count mismatch, malformed result, and unknown failures are terminal.

- [x] **Step 5: Run focused and mutation-oriented negative tests**

  Run: `python -m pytest tests/unit/connector/smartbi/test_result.py -q`

  Run: `python -m ruff check src/cardbi/connector/smartbi/result.py tests/unit/connector/smartbi/test_result.py`

  Run: `python -m mypy src/cardbi/connector/smartbi/result.py`

- [x] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/result.py tests/unit/connector/smartbi/test_result.py
  git commit -m "feat: validate SmartBI CLI outcomes"
  ```

### Task 5: Source-byte Evidence and Canonical UTF-8 Conversion

**Files:**
- Create: `src/cardbi/connector/smartbi/encoding.py`
- Test: `tests/unit/connector/smartbi/test_encoding.py`

**Interfaces:**
- Consumes: immutable source-export path, expected 29-column header, and expected CLI row count.
- Produces: `CanonicalCsvEvidence(source_file_size, source_sha256, canonical_file_size, canonical_sha256, columns, parsed_rows)` and writes a new UTF-8 canonical candidate without modifying source bytes.

- [x] **Step 1: Write failing conversion tests**

  Include GB18030-only characters, BOM/no-BOM behavior, CRLF and quoted newlines, commas/quotes, empty rows, exact 29-column header, short/long rows, invalid byte sequences, trailing partial records, huge fields under configured bounds, and source-file mutation during conversion. Verify exact source digest before and after and strict UTF-8 output.

- [x] **Step 2: Run and observe missing conversion module**

  Run: `python -m pytest tests/unit/connector/smartbi/test_encoding.py -q`

- [x] **Step 3: Implement streaming explicit conversion**

  Open the source as strict `gb18030`, parse and re-emit with Python `csv` into a separate UTF-8 file using deterministic newline and quoting rules. Compute source/canonical SHA-256 and sizes while streaming; fail closed on decode errors, schema width drift, row mismatch, or source mutation. Never modify or delete the source evidence.

- [x] **Step 4: Verify Round 1A accepts canonical output**

  Add a contract assertion that the resulting `data.csv` is accepted by the existing RAW verifier and `card_order2` parser once packaged, while feeding source GB18030 bytes directly remains rejected at the consumer boundary.

- [x] **Step 5: Run focused, contract, and static gates**

  Run: `python -m pytest tests/unit/connector/smartbi/test_encoding.py tests/contract/test_card_order2_ingestion.py -q`

  Run: `python -m ruff check src/cardbi/connector/smartbi/encoding.py tests/unit/connector/smartbi/test_encoding.py`

  Run: `python -m mypy src/cardbi/connector/smartbi/encoding.py`

- [x] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/encoding.py tests/unit/connector/smartbi/test_encoding.py tests/contract/test_card_order2_ingestion.py
  git commit -m "feat: preserve SmartBI source bytes and canonicalize CSV"
  ```

### Task 6: Immutable RAW Package Builder and Atomic Delivery

**Files:**
- Create: `src/cardbi/connector/smartbi/package.py`
- Modify: `src/cardbi/ingestion/raw_package.py`
- Modify: `src/cardbi/ingestion/raw_manifest.py`
- Modify: `docs/contracts/raw-package-v1.md`
- Test: `tests/unit/connector/smartbi/test_package.py`
- Test: `tests/contract/test_raw_package_contract.py`

**Interfaces:**
- Consumes: request, parsed CLI outcome, canonical/source evidence, safe extractor metadata, staging/archive roots.
- Produces: `PublishedRawPackage(relative_directory, manifest, source_evidence)` from `RawPackagePublisher.publish(...)`.

- [x] **Step 1: Write failing package-publication tests**

  Assert the canonical files `data.csv`, `manifest.json`, `cli-result.json`, `data.csv.sha256`, and final `COMPLETE`; add versioned source evidence files such as `source-export.csv` and `source-export.csv.sha256` without weakening the v1 consumer. Cover same-volume staging, fsync/close-before-rename, `COMPLETE` last, verifier-before-publish, destination collision, partial write, disk full, antivirus/file-lock simulation, cleanup of failed staging, and no overwrite of an existing run.

- [x] **Step 2: Run and observe missing package publisher**

  Run: `python -m pytest tests/unit/connector/smartbi/test_package.py tests/contract/test_raw_package_contract.py -q`

- [x] **Step 3: Define backward-compatible source evidence metadata**

  Version the producer evidence in `cli-result.json` or a dedicated strict sidecar while leaving required RAW v1 fields unchanged. Document exact names, hashes, encoding, retention, and consumer behavior. The canonical manifest continues to hash `data.csv` and exposes no secret path.

- [x] **Step 4: Implement atomic immutable publication**

  Build under `<staging>/<safe-unit>/<run_id>.partial`, write and flush every non-marker file, run `verify_raw_package` against the candidate, create and flush `COMPLETE`, then atomically rename to `<raw>/<source-alias>/<institution>/<date>/<run_id>`. If the destination exists, compare immutable evidence and recover an exact match; otherwise return `PACKAGE_CONFLICT`.

- [x] **Step 5: Run package, RAW, and ingestion contracts**

  Run: `python -m pytest tests/unit/connector/smartbi/test_package.py tests/contract/test_raw_package_contract.py tests/contract/test_card_order2_ingestion.py -q`

  Run: `python -m ruff check src/cardbi/connector/smartbi/package.py src/cardbi/ingestion tests/unit/connector/smartbi/test_package.py tests/contract`

  Run: `python -m mypy src/cardbi/connector/smartbi/package.py src/cardbi/ingestion`

- [x] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/package.py src/cardbi/ingestion docs/contracts/raw-package-v1.md tests/unit/connector/smartbi/test_package.py tests/contract
  git commit -m "feat: publish immutable SmartBI RAW packages"
  ```

### Task 7: MySQL Unit Ledger, Lease, Checkpoint, and Recovery

**Files:**
- Create: `migrations/versions/20260923_01_smartbi_extraction_ledger.py`
- Create: `src/cardbi/connector/smartbi/ledger.py`
- Modify: `ops/mysql/init/01-cardbi-init.sh`
- Test: `tests/unit/connector/smartbi/test_ledger.py`
- Test: `tests/integration/mysql/test_extraction_ledger.py`
- Test: `tests/integration/mysql/test_migrations.py`
- Test: `tests/integration/mysql/test_privileges.py`

**Interfaces:**
- Consumes: batch identity, run/attempt, lease owner/expiry, safe status/error, package identity/hash.
- Produces: `ExtractionLedgerRepository.acquire_unit(...)`, `start_attempt(...)`, `record_attempt(...)`, `confirm_package(...)`, `acknowledge(...)`, and `recover_unit(...)` with immutable commands/results.

- [x] **Step 1: Write failing schema and repository tests**

  Require one unit row per batch identity, append-only attempts, one confirmed package identity, monotonic states `pending → running → extracted → packaged → delivered → acknowledged`, UTC timestamps, bounded safe codes, owner lease fencing token, package/checkpoint atomicity, and indexes for due units and identity lookup.

- [x] **Step 2: Write real concurrency and crash-recovery tests**

  Against MySQL 8.4, race two workers, expire a lease, crash after source extraction, crash after package rename before DB confirmation, and crash after confirmation before acknowledgment. Prove an existing verified package advances recovery without another runner invocation and a loser never queries the source.

- [x] **Step 3: Run migration/integration tests and observe missing revision**

  Run: `python -m pytest tests/unit/connector/smartbi/test_ledger.py tests/integration/mysql/test_extraction_ledger.py tests/integration/mysql/test_migrations.py -q`

- [x] **Step 4: Implement the migration and least-privilege reconciliation**

  Add extraction unit/attempt/checkpoint tables with foreign keys, uniqueness, and composite indexes. Grant the ingestion/collector account only required table actions; do not add global privileges or DDL to runtime accounts. Provide tested downgrade that refuses destructive use when operational evidence must be retained.

- [x] **Step 5: Implement fixed-order transactional repository methods**

  Acquire the logical-unit row with `SELECT ... FOR UPDATE`, issue a fencing token, append each attempt, and confirm package plus checkpoint in one short transaction. Recover unknown outcomes by inspecting package identity and ledger before any retry decision.

- [x] **Step 6: Run migration, privilege, concurrency, and query-plan gates**

  Run: `python -m pytest tests/unit/connector/smartbi/test_ledger.py tests/integration/mysql/test_extraction_ledger.py tests/integration/mysql/test_migrations.py tests/integration/mysql/test_privileges.py -q`

  Run: `python -m alembic current`

  Expected: `20260923_01 (head)`.

- [x] **Step 7: Commit**

  ```powershell
  git add migrations src/cardbi/connector/smartbi/ledger.py ops/mysql tests/unit/connector/smartbi/test_ledger.py tests/integration/mysql
  git commit -m "feat: persist SmartBI extraction checkpoints"
  ```

### Task 8: SmartBiCliExtractor Orchestration and Bounded Retry

**Files:**
- Create: `src/cardbi/connector/smartbi/service.py`
- Modify: `src/cardbi/connector/smartbi/__init__.py`
- Modify: `src/cardbi/connector/__init__.py`
- Test: `tests/unit/connector/smartbi/test_service.py`
- Test: `tests/contract/test_smartbi_extractor_contract.py`

**Interfaces:**
- Consumes: command builder, temporary credential factory, runner, parser, converter, publisher, ledger, clock, and retry backoff policy.
- Produces: `SmartBiCliExtractor.extract(request) -> ExtractionResult`, structurally satisfying `SourceExtractor`.

- [x] **Step 1: Write failing orchestration tests**

  Test the exact sequence lease → health/preflight → temp profile → run → parse → convert → publish → confirm/checkpoint → result. Cover zero rows, terminal errors, retryable errors with fixed bounded backoff, cleanup after every path, package recovery, completed-unit no-op, lease loss, and cancellation. Assert no real subprocess or sleep is used in unit tests.

- [x] **Step 2: Add no-rerun and evidence-first recovery tests**

  Count injected runner calls. For acknowledged units, exact package recovery, unknown DB commit, and competing worker loss, assert zero additional CLI calls. For a transient pre-package failure, assert attempts never exceed settings and retain the same batch/run identity with incremented attempt evidence.

- [x] **Step 3: Run and observe missing extractor service**

  Run: `python -m pytest tests/unit/connector/smartbi/test_service.py tests/contract/test_smartbi_extractor_contract.py -q`

- [x] **Step 4: Implement one-way orchestration**

  Keep business parsing and ODS persistence out of the adapter. Return only safe `ExtractionResult`; ledger every state/attempt; never convert a failed package into success; close owned DB/process resources deterministically.

- [x] **Step 5: Implement bounded retry policy**

  Retry only parser-classified transient outcomes and only before a confirmed package. Reacquire/validate the fencing lease before each attempt. Unknown package/commit outcomes enter recovery, not retry.

- [x] **Step 6: Run focused and connector-wide gates**

  Run: `python -m pytest tests/unit/connector tests/unit/test_source_extractor.py tests/contract/test_smartbi_extractor_contract.py -q`

  Run: `python -m ruff check src/cardbi/connector tests/unit/connector tests/contract/test_smartbi_extractor_contract.py`

  Run: `python -m mypy src/cardbi/connector`

- [x] **Step 7: Commit**

  ```powershell
  git add src/cardbi/connector tests/unit/connector tests/contract/test_smartbi_extractor_contract.py
  git commit -m "feat: orchestrate managed SmartBI extraction"
  ```

### Task 9: Safe Events, Health Checks, and Alerts

**Files:**
- Create: `src/cardbi/connector/smartbi/events.py`
- Modify: `src/cardbi/observability/events.py`
- Test: `tests/unit/connector/smartbi/test_events.py`

**Interfaces:**
- Consumes: safe command identity, tool health, extraction states, aggregate counts/durations, checkpoint age, and disk-space status.
- Produces: allowlist-only JSON-ready `SmartBiExtractionEvent` and `SmartBiHealthEvent`.

- [x] **Step 1: Write failing allowlist and leak tests**

  Seed passwords, usernames, executable/profile/output paths, full argv, PAN-like values, authorization codes, source stderr, and transaction IDs through every input/exception. Assert serialized events contain only run ID, safe source alias, institution alias or approved ID policy, business date, state, attempt, duration, aggregate counts, tool version/expiry state, checkpoint age, disk health, and safe error code.

- [x] **Step 2: Run and observe missing event types**

  Run: `python -m pytest tests/unit/connector/smartbi/test_events.py -q`

- [x] **Step 3: Implement explicit event factories**

  Construct event mappings field by field; never serialize dataclasses/exceptions generically. Add alert decisions for expired/near-expiry CLI, authentication failure, stale checkpoint, disk threshold, repeated transient failure, source schema/count mismatch, and missing last success.

- [x] **Step 4: Run observability and redaction gates**

  Run: `python -m pytest tests/unit/connector/smartbi/test_events.py tests/unit/test_safe_events.py -q`

  Run: `python -m ruff check src/cardbi/connector/smartbi/events.py src/cardbi/observability tests/unit/connector/smartbi/test_events.py`

  Run: `python -m mypy src/cardbi/connector/smartbi/events.py src/cardbi/observability`

- [x] **Step 5: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/events.py src/cardbi/observability tests/unit/connector/smartbi/test_events.py tests/unit/test_safe_events.py
  git commit -m "feat: emit safe SmartBI extraction health events"
  ```

### Task 10: Fake CLI End-to-End Adapter Acceptance

**Files:**
- Create: `tests/fixtures/fake_smartbi_cli.py`
- Create: `tests/integration/smartbi/test_adapter_end_to_end.py`
- Create: `tests/integration/smartbi/test_failure_recovery.py`
- Modify: `pyproject.toml`

**Interfaces:**
- Consumes: the complete adapter through public interfaces and real filesystem/MySQL boundaries.
- Produces: deterministic proof that the adapter emits a verifiable, ingestible package without contacting SmartBI.

- [x] **Step 1: Build a deterministic fake CLI fixture**

  Support explicit scenarios through test-only environment: valid GB18030 export, zero rows, GB18030-only characters, delayed timeout, nonzero after write, truncated file, row-count mismatch, malformed result JSON, expired tool, auth failure, schema drift, and process child. The fixture must reject `--limit`, mismatched dates, multiple institutions, and missing isolated profile.

- [x] **Step 2: Write failing end-to-end tests**

  Run the real process runner against the fake executable/script, then verify package hashes, source evidence, UTF-8 canonical CSV, `verify_raw_package`, `ingest_verified_card_order2`, MySQL input commit compatibility, temporary-secret deletion, ledger/checkpoint state, and safe events.

- [x] **Step 3: Write failure and interruption tests**

  Cover every Review Focus item, including a crash window simulated between atomic rename and DB confirmation. Assert the second invocation recovers with no fake-CLI call by checking an external invocation counter.

- [x] **Step 4: Run the adapter integration suite**

  Run: `python -m pytest tests/integration/smartbi -q`

  Expected: all pass; test logs explicitly prove only the committed fake CLI path was invoked.

- [x] **Step 5: Run all ingestion and MySQL integration contracts**

  Run: `python -m pytest tests/contract tests/integration/mysql tests/integration/smartbi -q`

- [x] **Step 6: Commit**

  ```powershell
  git add pyproject.toml tests/fixtures/fake_smartbi_cli.py tests/integration/smartbi
  git commit -m "test: verify managed SmartBI adapter end to end"
  ```

### Task 11: Managed Windows Runner and Operations Contract

**Files:**
- Create: `ops/smartbi/invoke-cardbi-extraction.ps1`
- Create: `ops/smartbi/install-cardbi-extraction-task.ps1`
- Create: `ops/smartbi/cardbi-extraction.env.example`
- Create: `docs/operations/round-2-smartbi-collector.md`
- Modify: `README.md`
- Modify: `docs/依赖说明.md`
- Test: `tests/contract/test_smartbi_operations.py`

**Interfaces:**
- Consumes: installed CardBI package, injected managed service-account environment, MySQL DSN, and approved fixed roots.
- Produces: noninteractive one-unit execution and idempotent Task Scheduler installation instructions with safe exit/status behavior.

- [x] **Step 1: Write failing static operations-contract tests**

  Parse scripts to require explicit paths, noninteractive execution, no plaintext values, no `%USERPROFILE%`/personal config, no command echo, bounded execution, service restart policy, persistent schedule, safe log directory, and an environment example containing names only. Verify docs state that local CLI login is unsupported for production.

- [x] **Step 2: Run and observe missing scripts/docs**

  Run: `python -m pytest tests/contract/test_smartbi_operations.py -q`

- [x] **Step 3: Implement the invocation and scheduler scripts**

  Accept source alias, one institution, and one date; import secrets from the managed process environment; validate Python/CLI health; run the CardBI entry point; return stable exit codes. Install under a named service account with restart-after-reboot and overlap prevention; never embed credentials in Task Scheduler arguments.

- [x] **Step 4: Write the collector runbook**

  Document provisioning, least-privilege SmartBI account, environment injection, CLI renewal/expiry response, directory ACLs, disk/retention monitoring, health checks, retries, package recovery, schema/count failures, alerts, and the future official-API adapter replacement boundary. Include explicit instructions to migrate existing local CLI credentials into an approved secret source without printing them and to delete temporary profile files.

- [x] **Step 5: Run operations and secret-scan gates**

  Run: `python -m pytest tests/contract/test_smartbi_operations.py -q`

  Run: `rg -n "(?i)(password\s*=\s*[^<]|token\s*=\s*[^<]|[.]smartbiaic[/]config[.]json|USERPROFILE|--limit)" ops/smartbi docs/operations/round-2-smartbi-collector.md README.md .env.example`

  Expected: only explanatory prohibitions and placeholder variable names; no secret values or production `--limit`.

- [x] **Step 6: Commit**

  ```powershell
  git add ops/smartbi docs/operations/round-2-smartbi-collector.md README.md docs/依赖说明.md tests/contract/test_smartbi_operations.py
  git commit -m "docs: add managed SmartBI collector operations"
  ```

### Task 12: Round 2 Full Acceptance and Independent Review

**Files:**
- Modify: `README.md`
- Modify: `docs/CardBI-数据源稳定化与可信发布架构方案.md`
- Modify: `docs/superpowers/plans/2026-09-23-round-2-managed-smartbi-adapter.md`

**Interfaces:**
- Consumes: all Round 2 implementation and evidence.
- Produces: reviewed Round 2 acceptance record and a clean handoff to Round 3 without performing the 14 real extractions.

- [x] **Step 1: Run formatting and static analysis**

  Run: `python -m ruff format --check src tests`

  Run: `python -m ruff check src tests`

  Run: `python -m mypy src`

- [x] **Step 2: Run the complete test suite**

  Run: `python -m pytest -q`

  Record the exact pass/skip count and duration. Do not describe skipped integration tests as passed.

- [x] **Step 3: Verify migrations, privileges, and query plans**

  Run forward/downgrade/forward migration tests against only `cardbi-mysql-84`/`cardbi_test`; prove collector/ingestion accounts cannot DDL, read unrelated schemas, or broaden grants. Capture bounded `EXPLAIN ANALYZE` evidence for due-unit, identity, attempt, and checkpoint lookups.

- [x] **Step 4: Prove no real SmartBI request or sensitive artifact occurred**

  Inspect fake CLI invocation evidence, tracked files, process configuration, and test logs. Confirm no real CSV, `.env`, CLI config, credential, full command, full PAN, or temporary profile is tracked or retained. Confirm the unrelated MySQL container remains untouched.

- [x] **Step 5: Run independent reviews**

  Dispatch one reviewer for spec/plan compliance and one for code quality/security. Review the full Round 2 commit range, with emphasis on no-rerun recovery, source-byte evidence, command/credential isolation, atomic publication, concurrency fencing, least privilege, and log redaction.

- [x] **Step 6: Fix every Critical or Important finding with a fresh TDD cycle**

  For each accepted finding, first add a failing regression test, observe the failure, implement the minimum correction, rerun the affected suite, and ask the reviewer to verify closure. Record deferred Minor findings with rationale.

- [x] **Step 7: Re-run the complete acceptance matrix**

  Final evidence on the final reviewed tree: `1457 passed, 13 skipped in 2083.88s`;
  the six POSIX descriptor-launch tests separately passed in Linux.
  Ruff format/check, mypy, migration head `20261007_07`, migration/grant/query-plan
  coverage, secret/diff scans, and the fake-source one-invocation boundary passed.
  The independent Gate 0 review reported zero findings and separately passed
  `52 passed, 4 skipped` on the focused Windows check.

  Repeat Steps 1–4 after the final fix commit. Do not reuse pre-fix output as completion evidence.

- [x] **Step 8: Update status without executing Round 3**

  Mark completed checkboxes, update README and architecture implementation status to “Round 2 complete,” record exact verification evidence, and state that the 14-unit P0 extraction remains Round 3 and is constrained to one formal run per unit.

- [x] **Step 9: Commit**

  ```powershell
  git add README.md docs/CardBI-数据源稳定化与可信发布架构方案.md docs/superpowers/plans/2026-09-23-round-2-managed-smartbi-adapter.md
  git commit -m "docs: complete round 2 SmartBI adapter acceptance"
  ```

## Execution Method

Use **Subagent-driven development**, as previously selected by the user. A fresh implementation agent handles each task, followed by a fresh spec-compliance/code-quality review before the next dependent task. The main agent owns integration, preserves `.idea/`, and runs the final full acceptance matrix. No agent may invoke the real SmartBI source during Round 2.
