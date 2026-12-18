# Round 3 P0 Capability Validation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Execute and preserve a one-time, auditable capability validation for `刷卡交易订单2` covering two approved institutions and seven China-time business dates without ever repeating a formal SmartBI request merely to obtain a preferred result.

**Architecture:** Add a frozen P0 campaign contract above the accepted Round 2 single-unit extractor. A campaign coordinator performs a zero-source-effect readiness gate, dispatches exactly one unit at a time through the existing managed extractor, commits only verified immutable RAW packages through the existing offline ingestion/input-version path, and halts before the next source unit on any unresolved effect or contract failure. Reconciliation and discrepancy analysis read durable RAW, ledger, and input-version evidence only; they never query SmartBI again.

**Tech Stack:** Python 3.14, SQLAlchemy 2.x, Alembic, MySQL 8.4/InnoDB/utf8mb4, existing `SmartBiCliExtractor`, existing `card_order2.v1` ingestion, pytest, Ruff, mypy, managed Windows collector scripts.

**Spec:** `docs/CardBI-数据源稳定化与可信发布架构方案.md`

## Global Constraints

- Formal scope is exactly source resource `Iff80808101836a1f6a1fe2e5018383a6702c4dc0`, source alias `card_order2.v1`, closed institution registry `101590000109 -> SwiftPass(HongKong)` and `100570000001 -> AUB`, and business dates `2026-08-01` through `2026-08-07` under `Asia/Shanghai` business-date controls: 14 units total. The ID/name mapping is versioned and included in the manifest digest.
- One unit is `source_resource_id × institution_id × business_date`; command construction must keep `card_trade_time_s = card_trade_time_e = business_date`, one institution, and no `--limit`.
- A formal source request is allowed at most once per unit. Formal P0 settings structurally require `SmartBiSettings.max_attempts == 1` and a one-attempt source retry policy; readiness rejects any other value before campaign intent or a Round 2 attempt is created. Database transaction retries remain independently bounded because they cannot invoke SmartBI. A mismatch, zero rows, source failure, timeout, schema drift, partial result, or unknown source effect is analyzed from evidence and is never rerun to improve the outcome.
- P0 uses a stricter monotonic launch rule than ordinary Round 2 recovery: any durable evidence that a child was created or may have executed—including a Round 2 source attempt, launch record, `launched`, or `unknown` effect—permanently consumes that unit's formal launch allowance. Operator resolution may classify evidence and allow later unattempted units to continue, but never restores launch eligibility for the attempted unit. Only a claim proven to have failed before child creation and before any Round 2 source-attempt/launch evidence exists remains `not_attempted`.
- The campaign is fail-closed and sequential. Any attempted unit that is not `input_committed` stops automatic dispatch. Continuation may target only later unattempted units and requires an append-only decision containing actor, UTC time, affected unit, classified cause, evidence digest, scope assessment (`unit_local` only), and renewed readiness digest. Authentication, permission, CLI identity/expiry, parameter construction, schema drift, prohibited-field, manifest-tampering, database-grant, or unknown-effect failures are campaign-wide and cannot be continued within this campaign. Continuation never authorizes another launch for an attempted unit.
- Formal extraction must run through the Round 2 managed-node boundary with the approved CLI artifact SHA-256, isolated temporary CLI home, dedicated read-only account, dedicated collector database role, and managed RAW/staging roots. Personal SmartBI profiles, personal login sessions, and direct local CLI commands are prohibited.
- If no compliant managed collector node and dedicated source credential are available, formal execution stops at readiness with zero SmartBI requests. Do not substitute the developer computer or its personal CLI session.
- Exact completeness is `CLI rowCount = CLI totalRows = parsed CSV rows = RAW manifest raw_row_count`. `zero_rows` is source success with zero rows, not automatically a business zero.
- Preserve source bytes and canonical UTF-8 package evidence. All replays, ingestion retries, and reconciliation after extraction operate from immutable RAW only.
- IDs remain strings, money remains fixed-precision decimal with two displayed decimals, statuses remain `成功`/`失败`, and masked PAN remains a card-group observation key only. Campaign date controls use `Asia/Shanghai`; source timestamp text is preserved separately. Until independently confirmed, source timestamps are marked `timezone_unconfirmed`, and Round 3 makes no UTC/event-hour correctness claim from the parser default.
- Known `2026-08-01` observations are reconciliation evidence, not values to force: SwiftPass `14,052 RAW → 8,921 deduplicated`; AUB `37,069 RAW → 23,220 deduplicated`.
- No Round 4 DWD/DWS/ADS, metrics, snapshots, API, page, export, or report publication is implemented or published in this plan.
- No real transaction row, CSV payload, credential, CLI config, full command, full PAN, `authorization_code`, DSN, or personal path is committed or emitted in logs/reports.
- Use TDD for every production behavior. Tests use fake CLI and synthetic data except the explicitly labeled formal execution task.

## Review Focus

- A coordinator crash after process creation or commit uncertainty must leave the formal launch allowance consumed and must not authorize a second source invocation; Task 3 adds cut-point tests around every coordinator transition and counts durable Round 2 source attempts/contained child launches, not coordinator calls.
- Registration performs a census of all pre-existing Round 2 evidence for the 14 identities. Any prior source launch consumes the formal allowance. Adoption is allowed only when exact controls, source identity, institution/date, CLI identity, immutable package hash, and input lineage match; multiple launches or mismatched evidence are permanent protocol violations and yield `NOT_READY`, never a collapsed campaign attempt.
- A campaign definition altered after readiness must fail digest verification before source launch; Task 1 tests field order, unit order, and manifest tampering.
- A successful source export with incomplete rows, wrong institution/date, schema drift, or prohibited PAN must stop the campaign while preserving RAW evidence; Tasks 4 and 6 test each case.
- A report generated after partial campaign execution must clearly distinguish `not_attempted`, `source_attempted`, `raw_complete`, `input_committed`, `failed`, and `unresolved`; Task 5 tests all states without inventing zero values.

---

### Task 1: Frozen P0 Campaign Contract

**Files:**
- Create: `src/cardbi/p0/__init__.py`
- Create: `src/cardbi/p0/contract.py`
- Create: `tests/unit/p0/test_contract.py`
- Create: `docs/contracts/p0-campaign-v1.md`

**Interfaces:**
- Consumes: `BatchIdentity` and the Round 2 closed source registry.
- Produces: `P0Institution`, `P0CampaignManifest`, `P0Unit`, `P0_MANIFEST_V1`, and `build_round3_manifest() -> P0CampaignManifest`.

- [ ] **Step 1: Write failing exact-scope and canonical-digest tests**

  Test that `build_round3_manifest()` returns exactly 14 unique units in deterministic `(business_date, institution_id)` order, the exact closed ID/name mapping, exact resource/alias/date values, `Asia/Shanghai` business-date controls, `timezone_unconfirmed` source timestamp semantics, no source limit, and a stable SHA-256 over canonical UTF-8 JSON. Document and test exact runtime type checks for every manifest field; reject booleans for integer ordinals and subclass instances wherever canonical serialization depends on exact type. Test duplicate/missing units, multi-day units, reordered fields, and post-read tampering.

- [ ] **Step 2: Run the contract tests and observe the missing module**

  Run: `python -m pytest tests/unit/p0/test_contract.py -q`

  Expected: FAIL because `cardbi.p0.contract` does not exist.

- [ ] **Step 3: Implement the immutable contract**

  Define exact frozen dataclasses and strict constructors. `P0Unit` contains `ordinal: int`, `batch_identity: BatchIdentity`, and source parameters fixed to one institution and one date. `P0CampaignManifest` contains `contract_version`, `campaign_id`, `timezone`, ordered units, creation metadata that does not affect unit identity, and `manifest_sha256`. Reject extension keys and non-canonical values.

- [ ] **Step 4: Document P0 Campaign Contract v1**

  Specify scope, canonical serialization, unit identity, source-attempt meaning, stop states, evidence references, and the prohibition on source reruns. Do not include credentials or real row data.

- [ ] **Step 5: Run focused and static gates**

  Run: `python -m pytest tests/unit/p0/test_contract.py tests/unit/test_source_extractor.py -q`

  Run: `python -m ruff format --check src tests && python -m ruff check src tests && python -m mypy src`

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/p0 docs/contracts/p0-campaign-v1.md tests/unit/p0/test_contract.py
  git commit -m "feat: freeze Round 3 P0 campaign contract"
  ```

### Task 2: Durable Campaign Evidence and Privileges

**Files:**
- Create: `migrations/versions/20261008_08_p0_campaign_evidence.py`
- Create: `src/cardbi/p0/repository.py`
- Create: `tests/integration/mysql/test_p0_campaign.py`
- Modify: `docker/mysql/post-migration/02-cardbi-runtime-grants.sh`
- Modify: `tests/integration/mysql/test_migrations.py`
- Modify: `tests/integration/mysql/test_privileges.py`
- Modify: `tests/integration/mysql/test_query_plans.py`

**Interfaces:**
- Consumes: `P0CampaignManifest`, existing SmartBI unit/attempt/package tables, ingestion batch, and immutable input-version tables.
- Produces: `P0CampaignRepository.register(manifest)`, `inspect(campaign_id)`, `create_intent(campaign_id, expected_manifest_sha256)`, `inspect_intent(intent_token)`, `attach_source_evidence(...)`, `attach_input_evidence(...)`, `record_continuation(...)`, and typed `P0CampaignEvidence`/`P0UnitEvidence`.

- [ ] **Step 1: Write failing migration, repository, concurrency, and privilege tests**

  Cover fresh install, upgrade from revision 07, downgrade refusal once campaign/source evidence exists, forward/downgrade/forward on an empty campaign schema, exact 14-unit registration, same-manifest idempotency, altered-manifest rejection, fixed lock order, concurrent intent serialization, and adoption of matching pre-existing RAW/input evidence without a source request. Test dangling, mismatched, duplicate, and contradictory Round 2 references. Verify collector can create/attach only execution-intent and source-evidence references; ingestion can attach input-version evidence; operator continuation is append-only through a definer procedure; API-read has no access yet.

- [ ] **Step 2: Run focused MySQL tests and observe missing revision/repository**

  Run: `python -m pytest tests/integration/mysql/test_p0_campaign.py tests/integration/mysql/test_migrations.py tests/integration/mysql/test_privileges.py -q`

  Expected: FAIL because revision 08 and the repository are absent.

- [ ] **Step 3: Implement revision 08 and typed repository**

  Add immutable `p0_campaign`, ordered `p0_campaign_unit`, append-only `p0_execution_intent`, append-only `p0_managed_node_approval`, and append-only `p0_continuation_audit` evidence plus operator-only approval/continuation procedures. `p0_campaign_unit` stores only frozen scope, ordinal, campaign control state, monotonic `formal_launch_consumed`, and immutable foreign-key references to Round 2/input evidence. Source attempt/effect/package status is never copied or independently advanced; derived states follow one documented precedence table. In a short transaction, lock unit then campaign, recheck digest/stop rules, persist a unique execution-intent token, and commit. Recovery never expires an intent into launch permission by time alone; it reconciles exact Round 2 evidence first. Use binary identities, explicit checks, named indexes, InnoDB/utf8mb4, UTC timestamps, and operation-specific unknown-commit inspection. Never use `REPLACE INTO` or generic fact upserts.

- [ ] **Step 4: Converge least-privilege grants**

  Extend the post-migration grant script with an explicit table/column/procedure privilege matrix and revoke-before-grant convergence. Collector may attach only intent/source references; ingestion alone may attach input evidence. Operator has `EXECUTE` only on managed-node approval, continuation, readiness-inspection, and safe campaign-status/report procedures, with no direct mutation rights on approval/continuation audit tables or underlying source/input tables. Migration/runtime roles remain separated. Add negative tests for direct audit mutation, DDL, deletion, cross-schema reads, and privilege escalation.

- [ ] **Step 5: Verify bounded query plans and migrations**

  Run: `python -m pytest tests/integration/mysql/test_p0_campaign.py tests/integration/mysql/test_migrations.py tests/integration/mysql/test_privileges.py tests/integration/mysql/test_query_plans.py -q`

  Expected: PASS with bounded named indexes for campaign identity, next-unit, execution-intent, source-attempt, package, and input-version lookups. Prove 07→08, empty 08→07→08, and populated-08 downgrade refusal. Document roll-forward plus backup/restore recovery for populated revision 08, including campaign tables, procedures, grants, RAW/input references, and restoration reconciliation; capture `SHOW GRANTS` and prove runtime roles cannot execute migrations.

- [ ] **Step 6: Commit**

  ```powershell
  git add migrations/versions/20261008_08_p0_campaign_evidence.py src/cardbi/p0/repository.py docker/mysql/post-migration/02-cardbi-runtime-grants.sh tests/integration/mysql
  git commit -m "feat: persist P0 campaign evidence"
  ```

### Task 3: Zero-Effect Readiness Gate and Sequential Coordinator

**Files:**
- Create: `src/cardbi/p0/readiness.py`
- Create: `src/cardbi/p0/attestation.py`
- Create: `src/cardbi/p0/coordinator.py`
- Create: `tests/unit/p0/test_readiness.py`
- Create: `tests/unit/p0/test_attestation.py`
- Create: `tests/unit/p0/test_coordinator.py`
- Create: `tests/integration/p0/test_coordinator_recovery.py`

**Interfaces:**
- Consumes: `P0CampaignRepository`, `SmartBiCliExtractor`, `SmartBiSettings`, `DatabaseSettings`, operator-approved `ManagedNodeAttestation`, frozen manifest digest, execution-intent token, and existing source-effect/RAW/input evidence.
- Produces: `P0ReadinessService.check(manifest) -> P0ReadinessReport`, `P0Coordinator.next_action(campaign_id) -> P0Action`, and `P0Coordinator.execute_next(campaign_id, expected_manifest_sha256) -> P0UnitOutcome`.

- [ ] **Step 1: Write failing readiness tests with zero fake-source invocations**

  Require `max_attempts == 1`, exact approved CLI version/SHA/expiry, dedicated managed roots, collector database identity/TLS, sufficient bounded disk, schema head 08, exact grants, 14-unit manifest, and a fresh allowlisted managed-node attestation. The canonical attestation contains node identity, OS/service account, scheduler identity, CLI identity/expiry, root ACL evidence, database `CURRENT_USER()`/TLS identity, dedicated read-only source-account approval reference, and time-sync evidence. Its SHA-256 must match an immutable digest registered through an operator-only approval procedure and audit row before readiness; runtime environment fields cannot self-approve it. Hostname, username, path shape, or environment presence alone is not proof. Census all pre-existing Round 2 evidence before registering readiness. Every failed readiness check creates zero new contained-child launches, zero new Round 2 source attempts, and no new execution intent; existing census counts remain unchanged and are reported separately.

- [ ] **Step 2: Write failing coordinator state-machine and crash-cut tests**

  Test deterministic first-unattempted selection, one active unit only, no automatic loop, a retryable source failure with exactly one child launch, permanent launch consumption for attempted/failed/launched/unknown units even after operator resolution, halt on package/input discrepancies, strict adoption of confirmed evidence, manifest digest mismatch, concurrent workers, and crashes before intent commit, after intent commit/no child, after child creation/before launch record, after launch record, after RAW publication, and after input commit. Assert monotonic `formal_launch_consumed` from Round 2 evidence. A pre-child claim with no Round 2 attempt/launch evidence may remain `not_attempted`; no other state can regain launch eligibility.

- [ ] **Step 3: Run tests and observe missing services**

  Run: `python -m pytest tests/unit/p0 tests/integration/p0/test_coordinator_recovery.py -q`

  Expected: FAIL because readiness/coordinator services are absent.

- [ ] **Step 4: Implement readiness and one-unit execution**

  Readiness is read-only with respect to SmartBI and returns typed safe findings. `execute_next` first commits a unique intent in a short unit-then-campaign transaction, then passes that token into the Round 2 attempt identity outside the transaction. The formal extractor is constructed with a structurally fixed one-attempt source policy. It invokes at most one contained child, attaches exact Round 2 evidence in a second idempotent short transaction, records the outcome, and returns without iterating to another unit. Recovery reconciles intent, attempt, launch, effect, package, and input evidence before any decision. Round 2 evidence remains authoritative for facts, while P0's monotonic launch-consumption rule is stricter than ordinary operator recovery.

- [ ] **Step 5: Run focused, recovery, and redaction gates**

  Run: `python -m pytest tests/unit/p0 tests/integration/p0/test_coordinator_recovery.py tests/integration/smartbi/test_effect_breaker.py tests/integration/smartbi/test_launch_transaction.py tests/integration/smartbi/test_failure_recovery.py -q`

  Run: `python -m ruff check src tests && python -m mypy src`

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/p0 tests/unit/p0 tests/integration/p0
  git commit -m "feat: add fail-closed P0 coordinator"
  ```

### Task 4: RAW-Only Ingestion and Input Commit

**Files:**
- Create: `src/cardbi/p0/ingestion.py`
- Create: `tests/unit/p0/test_ingestion.py`
- Create: `tests/integration/p0/test_input_commit.py`
- Modify: `src/cardbi/persistence/models.py`

**Interfaces:**
- Consumes: verified immutable RAW package, `ingest_verified_card_order2`, `InputCommitService`, and campaign-unit evidence.
- Produces: `P0IngestionService.commit_unit(campaign_id, ordinal) -> P0InputOutcome`, `P0CampaignRepository.attach_input_evidence(campaign_id, ordinal, input_version_id)`, and replay-safe package-to-input lineage verification.

- [ ] **Step 1: Write failing RAW replay and rejection tests**

  Cover exact controls equality, 29-column schema, China-time day/institution coverage, amount precision, statuses, prohibited PAN, null candidate key quarantine, same-key same-content duplicate, same-key different-content conflict, zero rows, incomplete package, and package hash mismatch. Assert no SmartBI runner/import is reachable from this module.

- [ ] **Step 2: Write failing MySQL commit/recovery tests**

  Test first commit, identical RAW replay, connection loss before/after input commit, existing input-version adoption, partial-evidence integrity failure, attachment failure before/after commit, exact-tuple attachment inspection, and contradictory attachment rejection. Replaying RAW may be repeated; contained-child launch and source-attempt counters must not change.

- [ ] **Step 3: Implement RAW-only ingestion boundary**

  Resolve the package only through durable campaign/source evidence, verify it, build the existing candidate, and commit through `InputCommitService`. Campaign attachment is a separate idempotent transaction keyed by `(campaign_id, ordinal, input_version_id)` and allowed only after `inspect_commit` proves a fully committed input whose batch identity, run ID, RAW digest, and package reference match the unit. On unknown attachment outcome, inspect that exact tuple; partial or contradictory evidence halts the campaign. Ingestion role alone may attach; collector cannot. A rejected candidate records findings and halts without deleting RAW.

- [ ] **Step 4: Run ingestion, persistence, and reconciliation fixtures**

  Run: `python -m pytest tests/unit/p0/test_ingestion.py tests/integration/p0/test_input_commit.py tests/contract/test_card_order2_ingestion.py tests/integration/mysql/test_input_commit.py -q`

- [ ] **Step 5: Commit**

  ```powershell
  git add src/cardbi/p0/ingestion.py src/cardbi/persistence/models.py tests/unit/p0/test_ingestion.py tests/integration/p0/test_input_commit.py
  git commit -m "feat: commit P0 inputs from immutable RAW"
  ```

### Task 5: Capability and Discrepancy Report

**Files:**
- Create: `src/cardbi/p0/report.py`
- Create: `src/cardbi/operations/p0_validate.py`
- Create: `src/cardbi/security/evidence_scan.py`
- Create: `ops/p0/capture-round3-host-baseline.ps1`
- Create: `ops/p0/verify-round3-preflight.ps1`
- Create: `tests/unit/p0/test_report.py`
- Create: `tests/contract/test_p0_operations.py`
- Create: `tests/contract/test_p0_preflight_scripts.py`
- Create: `tests/unit/security/test_evidence_scan.py`
- Create: `docs/operations/round-3-p0-validation.md`

**Interfaces:**
- Consumes: frozen manifest and typed campaign/source/package/input evidence.
- Produces: redacted `P0CapabilityReport`, canonical JSON/Markdown renderers, exact `python -m cardbi.operations.p0_validate` commands, `python -m cardbi.security.evidence_scan --tracked --evidence-root <path>`, and safe host-baseline/preflight PowerShell verifiers.

- [ ] **Step 1: Write failing capability-state/report tests**

  Model orthogonal `source_effect`, `raw_state`, `input_state`, and `campaign_state` fields. Define and test a precedence table deriving one display state from `not_attempted`, `source_attempted`, `raw_complete`, `input_committed`, `failed`, and `unresolved`; a failed input must not erase complete RAW evidence. Totals are derived from evidence; genuine zero differs from unavailable; discrepancy reasons are restricted to source change, parameter mismatch, schema change, candidate-key failure, same-key content change, or incomplete extraction. Test the two 2026-08-01 observations as comparisons, never expected-value assertions.

- [ ] **Step 2: Write failing CLI and leak tests**

  Specify and contract-test every command: `python -m cardbi.operations.p0_validate manifest --output <managed-path>` uses no DB role; `readiness --campaign-id <id> --manifest-sha256 <sha>` uses `DatabaseRole.OPERATOR` and only the readiness procedure; `status --campaign-id <id> --manifest-sha256 <sha>` and `report --campaign-id <id> --manifest-sha256 <sha> --output <managed-path>` use `DatabaseRole.OPERATOR` and safe procedures; `execute-next --campaign-id <id> --manifest-sha256 <sha>` uses `DatabaseRole.COLLECTOR`; `ingest --campaign-id <id> --ordinal <1..14> --manifest-sha256 <sha>` uses `DatabaseRole.INGESTION`. Unknown/extra arguments, missing digest, wrong role, or forbidden output path fail before side effects. Require one unit per `execute-next`, JSON safe events, exact stdout/stderr schemas, and closed exit codes `0 success`, `10 invalid`, `20 not_ready`, `30 stopped`, `40 failed`, `50 unresolved`, `60 internal`. `status`/`report` load neither `SmartBiSecret` nor runner modules. Evidence-scan tests cover credentials, DSNs, personal paths, full commands, source rows, authorization codes, full-PAN patterns, approved masked synthetic fixtures, binary/non-UTF-8 files, links/reparse points, and redacted output; findings expose only safe rule IDs/counts.

- [ ] **Step 3: Implement report and operations boundary**

  Render coverage, exact counts, unit states, source/tool evidence, RAW/input identities, duplicate/conflict/quarantine counts, and discrepancy analysis. Do not calculate Round 4 business metrics. Mutating commands use environment-provided roles and fail closed when readiness or campaign state is not exact.

- [ ] **Step 4: Write the executable runbook**

  Document managed-node prerequisites, zero-effect readiness, frozen digest review, one-unit execution, evidence capture, stop/continuation rules, RAW-only replay, and incident escalation. Explicitly prohibit using the developer computer or personal CLI session for formal execution.

- [ ] **Step 5: Run operations, report, and security gates**

  Run: `python -m pytest tests/unit/p0/test_report.py tests/contract/test_p0_operations.py tests/contract/test_p0_preflight_scripts.py tests/unit/security/test_evidence_scan.py -q`

  Run: `python -m ruff format --check src tests && python -m ruff check src tests && python -m mypy src`

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/p0/report.py src/cardbi/operations/p0_validate.py src/cardbi/security/evidence_scan.py ops/p0 tests/unit/p0/test_report.py tests/contract/test_p0_operations.py tests/contract/test_p0_preflight_scripts.py tests/unit/security/test_evidence_scan.py docs/operations/round-3-p0-validation.md
  git commit -m "feat: report P0 capability evidence"
  ```

### Task 6: Fourteen-Unit Synthetic Dress Rehearsal

**Files:**
- Create: `tests/e2e/test_p0_dress_rehearsal.py`
- Create: `tests/fixtures/p0/README.md`
- Modify: `tests/fixtures/fake_smartbi_cli.py`
- Modify: `tests/integration/smartbi/harness.py`

**Interfaces:**
- Consumes: Tasks 1–5 end-to-end boundaries.
- Produces: deterministic proof that the campaign can complete 14 synthetic units and halts safely at every failure class.

- [ ] **Step 1: Write the failing successful 14-unit rehearsal**

  Assert exactly 14 distinct contained-child launches and 14 durable Round 2 source attempts, 14 immutable RAW packages, 14 campaign unit observations, 14 committed input versions, deterministic unit order, no secrets, and a complete capability report. Replay all 14 RAW packages and assert launch/attempt counters remain 14.

- [ ] **Step 2: Write failing halt-matrix rehearsals**

  Parameterize authentication failure, expiry, retryable timeout, zero rows, partial rows, schema drift, wrong institution/date, prohibited PAN, package uncertainty, input-commit uncertainty, coordinator crash, manifest tampering, and accepted/rejected continuation causes. Assert source-internal retry is disabled, no later unit is invoked automatically, attempted units never launch twice, campaign-wide causes cannot continue, and a `unit_local` continuation targets only later unattempted units after renewed readiness.

- [ ] **Step 3: Extend only the deterministic fake CLI fixture**

  Add closed scenario values and synthetic rows sufficient for the dress rehearsal; preserve the fixture's zero-side-effect rejection and atomic invocation counter contracts.

- [ ] **Step 4: Run the dress rehearsal and connector/persistence regression suites**

  Run: `python -m pytest tests/e2e/test_p0_dress_rehearsal.py tests/integration/smartbi tests/integration/mysql tests/contract -q`

- [ ] **Step 5: Commit**

  ```powershell
  git add tests/e2e/test_p0_dress_rehearsal.py tests/fixtures/p0 tests/fixtures/fake_smartbi_cli.py tests/integration/smartbi/harness.py
  git commit -m "test: rehearse the P0 campaign offline"
  ```

### Task 7: Round 3 Preflight Acceptance

**Files:**
- Modify: `docs/operations/round-3-p0-validation.md`
- Modify: `docs/superpowers/plans/2026-10-08-round-3-p0-capability-validation.md`

**Interfaces:**
- Consumes: complete offline implementation and synthetic dress rehearsal.
- Produces: a reviewed, immutable readiness package and an explicit `READY` or `NOT_READY` decision with zero formal source requests.

- [ ] **Step 1: Run formatting, lint, typing, and the complete configured suite**

  Run: `python -m ruff format --check src tests migrations`

  Run: `python -m ruff check src tests migrations`

  Run: `python -m mypy src`

  Run: `python -m pytest -q`

- [ ] **Step 2: Verify migration, grant, query-plan, secret, and no-source evidence**

  Run: `python -m pytest tests/integration/mysql/test_p0_campaign.py tests/integration/mysql/test_migrations.py tests/integration/mysql/test_privileges.py tests/integration/mysql/test_query_plans.py -q`

  Run: `python -m alembic heads`

  Run: `python -m cardbi.security.evidence_scan --tracked --evidence-root docs/evidence`

  Run: `git status --porcelain=v1 --ignored`

  Run before the acceptance matrix: `pwsh -NoProfile -File ops/p0/capture-round3-host-baseline.ps1 -OutputPath .superpowers/round3-host-baseline.json`

  Run after the matrix: `pwsh -NoProfile -File ops/p0/verify-round3-preflight.ps1 -BaselinePath .superpowers/round3-host-baseline.json -RequireZeroFormalSource -OutputPath .superpowers/round3-preflight.json`

  Both scripts read secrets only from environment, write under ignored `.superpowers`, and emit safe aggregate JSON. The verifier must report `status=ready`, unchanged 3306 container identity/start time/restart count, MySQL target exactly `127.0.0.1:3307/cardbi_test`, schema head 08, managed-root ACL/retention checks passed, and zero new formal contained-child/source-attempt evidence. The scanner fails on credentials, DSNs, personal paths, full commands, source rows, authorization codes, or disallowed card data and emits only safe rule IDs/counts. Record commands, contract versions, exit codes, and redacted findings; committed identities may be approved opaque digests only, never paths or surrogate database IDs.

- [ ] **Step 3: Independently review the full Round 3 preflight implementation**

  Require separate spec-compliance and code-quality/security reviews, fix every Critical/Important finding by TDD, and rerun the full matrix after the final fix.

- [ ] **Step 4: Generate and freeze the formal campaign manifest**

  Produce canonical manifest JSON and SHA-256 from code, register it once in the P0 campaign repository, and record the digest in the runbook. The artifact contains only approved non-sensitive campaign contract metadata: resource/alias, closed institution ID/name mapping, business dates, business-date timezone, source-timezone confirmation state, canonical source controls, contract/campaign identity, ordered units, creation metadata, and digest—never credentials, paths, or row data.

- [ ] **Step 5: Run managed-node readiness with zero source effect**

  Verify a fresh canonical managed-node attestation whose SHA-256 was registered through the operator-only approval procedure: node and service account, scheduler identity, dedicated read-only source-account approval, CLI artifact/version/expiry, root ACLs, database `CURRENT_USER()`/TLS identity, storage, and time synchronization. If its approved digest is absent/mismatched or any item is missing/stale—including the absence of a non-personal managed node—record `NOT_READY`, execute zero formal source units, and stop Task 8.

- [ ] **Step 6: Commit readiness evidence and status**

  Commit only redacted documentation, manifest identity/digest, and safe aggregate evidence. Never commit `.env`, CLI configuration, credentials, paths, or transaction data.

### Task 8: One-Time Formal P0 Execution

**Files:**
- Modify: `docs/operations/round-3-p0-validation.md`
- Create: `docs/evidence/round-3-p0-summary.md`

**Interfaces:**
- Consumes: a `READY` Task 7 decision, frozen manifest digest, managed-node boundary, and Tasks 1–6 production code.
- Produces: at most one formal source attempt per unit, immutable RAW/input evidence, and a redacted capability/discrepancy summary.

- [ ] **Step 1: Confirm the formal execution gate**

  Recheck manifest digest, renewed attestation/readiness digest, schema/grants, dedicated managed identity, approved CLI SHA/expiry, roots/storage, `max_attempts == 1`, and the pre-existing-evidence census. Persist the check before each unit. Zero prior attempt/launch evidence is required for a new launch; any prior child/attempt/launch/unknown evidence permanently consumes that unit and forbids execution.

- [ ] **Step 2: Execute exactly one unit**

  Run `python -m cardbi.operations.p0_validate execute-next --campaign-id <id> --manifest-sha256 <sha256>` once. Capture its safe event, execution-intent token, contained-child count, durable Round 2 attempt/effect state, RAW completeness, and launch-consumption evidence. Do not issue a second command for that unit under any result.

- [ ] **Step 3: Ingest and reconcile that unit from immutable RAW**

  If RAW is complete, run `ingest` and record input-version, accepted/duplicate/conflict/quarantine counts. Re-run ingestion from the same RAW to prove idempotency without changing contained-child launch or durable source-attempt counts.

- [ ] **Step 4: Apply the stop rule**

  Automatic progress stops after every unit because `execute-next` handles only one unit. The next operator action is permitted without a continuation decision only when the current unit is `input_committed`, all completeness/contract checks pass, no unresolved effect exists, and no unexpected discrepancy indicates a systemic issue. Otherwise stop and generate a discrepancy report. Only an accepted `unit_local` continuation decision may target a later unattempted unit; campaign-wide failures stop permanently. Never rerun the attempted unit.

- [ ] **Step 5: Repeat Steps 1–4 for remaining unattempted units**

  Maximum formal contained-child launches and durable Round 2 source attempts is 14. Each iteration is a separately observed operator action; no batch loop can cross a failed unit.

- [ ] **Step 6: Generate the final capability report**

  Record all 14 unit states (including unattempted units if execution stopped), exact source/parsed/accepted/duplicate/conflict/quarantine counts, completeness evidence, historical 2026-08-01 comparisons, discrepancy classifications, CLI/app versions, manifest/input identities, and confirmed/unconfirmed timezone findings. Include no transaction rows or secrets.

- [ ] **Step 7: Commit only the redacted summary**

  ```powershell
  git add docs/evidence/round-3-p0-summary.md docs/operations/round-3-p0-validation.md
  git commit -m "docs: record Round 3 P0 capability evidence"
  ```

### Task 9: Round 3 Acceptance and Handoff

**Files:**
- Modify: `README.md`
- Modify: `docs/CardBI-数据源稳定化与可信发布架构方案.md`
- Modify: `docs/superpowers/plans/2026-10-08-round-3-p0-capability-validation.md`

**Interfaces:**
- Consumes: final P0 campaign evidence, whether complete or safely stopped.
- Produces: an independently reviewed Round 3 conclusion and exact input boundary for Round 4.

- [ ] **Step 1: Reconcile source, RAW, campaign, and input evidence**

  For each unit with `formal_launch_consumed`, prove durable Round 2 source-attempt count is exactly one and contained-child count is zero or one according to preserved launch evidence; classify a zero-child consumed case as failed-before-child evidence. For every successfully launched unit, prove both counts are exactly one. Any count above one is a protocol violation. For truly unattempted units, both counts are zero. Completeness equations must hold or be explicitly failed; immutable RAW and matching input lineage are required wherever those stages completed.

- [ ] **Step 2: Reconcile 2026-08-01 observations without forcing equality**

  Compare SwiftPass `14,052 → 8,921` and AUB `37,069 → 23,220`. If values differ, classify and explain from preserved evidence; do not query again or alter rules/fixtures.

- [ ] **Step 3: Independently review the campaign evidence and no-rerun proof**

  Review manifest integrity, managed-node provenance, unit counters, stop/continuation decisions, RAW/input lineage, discrepancy claims, redaction, and Round 4 eligibility. A stopped-but-truthful campaign may be accepted as a capability finding; it must not be mislabeled as complete coverage.

- [ ] **Step 4: Update status and Round 4 boundary**

  Mark Round 3 `complete` only if all 14 units reached the required accepted state. Otherwise mark the exact campaign outcome and blockers without inventing coverage. List the immutable input versions eligible for Round 4; unsupported dates/modules remain unavailable.

- [ ] **Step 5: Run final static/full-suite gates and commit**

  Run: `python -m ruff format --check src tests migrations`

  Run: `python -m ruff check src tests migrations`

  Run: `python -m mypy src`

  Run: `python -m pytest -q`

  Run: `python -m pytest tests/e2e/test_p0_dress_rehearsal.py tests/integration/p0 tests/integration/mysql/test_p0_campaign.py tests/integration/mysql/test_migrations.py tests/integration/mysql/test_privileges.py tests/integration/mysql/test_query_plans.py -q`

  Run: `python -m cardbi.security.evidence_scan --tracked --evidence-root docs/evidence`

  Run: `git status --porcelain=v1 --ignored`

  Run: `pwsh -NoProfile -File ops/p0/verify-round3-preflight.ps1 -BaselinePath .superpowers/round3-host-baseline.json -ExpectedCampaignId <id> -OutputPath .superpowers/round3-final-verification.json`

  The final verifier requires per-unit child/attempt counts consistent with `formal_launch_consumed`, no count above one, immutable RAW/input lineage, unchanged 3306 evidence, managed-root ACL/retention compliance, and no unresolved contradiction. Capture exact results and commit status documents.

## Execution Method

Use **Subagent-driven development**, as previously selected by the user. Tasks 1–7 and 9 use fresh implementers plus independent task reviews. Task 8 is a controlled external-side-effect task: no subagent may improvise commands or bypass the frozen coordinator; the main agent observes each unit, records authoritative evidence, and stops on the defined conditions. No implementation task may use the real source before Task 7 produces `READY`.
