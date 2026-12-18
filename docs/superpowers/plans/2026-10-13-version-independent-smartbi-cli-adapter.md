# Version-Independent SmartBI CLI Adapter Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace CardBI's version-pinned, GB18030-only, plaintext-profile SmartBI adapter with a capability-contract adapter that accepts future CLI versions when their approved behavior is unchanged, preserves original RAW bytes, and keeps personal probes structurally outside formal ingestion.

**Architecture:** A closed capability profile selects tested command, result, encoding, and profile-binding implementations; the CLI version remains bounded audit text and never selects behavior. Managed extraction binds an approved executable digest, capability-profile digest, encrypted service profile, authoritative row count, strict CSV detection, SourceEvidenceV2, and the existing fenced RAW publisher. A separate dependency-light probe shares only pure inspection/parsing components and cannot reach MySQL, P0, RAW publication, warehouse, reporting, or checkpoint code. This plan amends the obsolete version/encoding/credential assumptions in the existing Round 2 and Round 3 plans; it does not reopen already accepted warehouse, metric, API, page, export, or deployment scope.

**Tech Stack:** Python 3.14, dataclasses/Pydantic, subprocess argument vectors, MySQL 8.4, SQLAlchemy 2.x, Alembic, pytest 9.1, Ruff 0.15.6, mypy 1.19.1

**Spec:** `docs/superpowers/specs/2026-10-13-smartbi-cli-capability-contract-design.md`

## Global Constraints

- Do not add a SmartBI CLI version allowlist or select command/result/encoding/profile behavior from a version string.
- Managed execution still requires an exact executable path and SHA-256 plus an exact capability-profile SHA-256.
- Supported capability IDs are closed in code: `business-view-query-v1`, `native-ok-data-meta-v1`, `explicit-limit-zero-v1`, `exact-card-order2-header-detect-v1`, and `cli-existing-encrypted-profile-v1`.
- Formal extraction always passes `--limit 0`, exactly one view, one institution, and equal start/end dates; no CLI preview default is accepted.
- No code may create, copy, parse, decrypt, or log SmartBI credentials or `config.json`; it binds an existing CLI-created encrypted profile only.
- Preserve original source bytes and detected encoding; canonical `data.csv` remains strict UTF-8 without BOM and RAW Package Contract v1 remains the downstream boundary.
- Historical SourceEvidenceV1/RAW packages remain readable and immutable; new production packages use SourceEvidenceV2 and cannot downgrade.
- Personal probe results are nonformal and cannot register/consume P0, publish RAW, write MySQL, advance checkpoints, build snapshots, or publish reports.
- Automated implementation and acceptance use synthetic fixtures only. Do not repeat the 2026-10-13 SmartBI business query.
- P0 permits one formal source launch per unit and no automatic source retry. Outside P0, retry remains bounded and only follows evidence that no source effect occurred.
- No full PAN, authorization data, account key, profile path, argv, native diagnostics, source rows, credential, DSN, or personal path may enter logs, exceptions, fixtures, evidence, or Git.
- No business table, metric, API, page, or report semantic changes are in scope; the last published snapshot remains readable on acquisition failure.

## Review Focus

- A future version string with identical capability behavior must pass, while executable/profile digest drift must fail closed — pinned by Task 1 and Task 2 tests.
- A native envelope with renamed, duplicated, missing, contradictory, oversized, or differently typed required fields must never be guessed — pinned by Task 4 tests.
- UTF-8, UTF-8 BOM, and GB18030 inputs must select exactly one decoder; ambiguous/mutated/wrong-header input must fail without a visible candidate — pinned by Task 5 tests.
- Historical SourceEvidenceV1 must replay, while V2 binds original bytes, detected encoding, executable, and capability profile without allowing downgrade — pinned by Task 6 tests.
- Personal mode must be unable to construct any formal effect, and recovery/unknown outcomes must never cause a second source launch — pinned by Task 7, Task 8, and Task 9 tests.

---

### Task 1: Closed Capability Profile and Version-Independent Settings

**Files:**
- Create: `src/cardbi/connector/smartbi/capability.py`
- Create: `ops/smartbi/capability-profiles/smartbi-native-query-v1.json`
- Create: `tests/unit/connector/smartbi/test_capability.py`
- Modify: `src/cardbi/connector/smartbi/settings.py`
- Modify: `src/cardbi/connector/smartbi/__init__.py`
- Modify: `tests/unit/connector/smartbi/test_settings.py`
- Modify: `.env.example`
- Modify: `ops/smartbi/cardbi-extraction.env.example`

**Interfaces:**
- Produces: `SmartBiProfileMode(StrEnum)` with only `MANAGED_SERVICE = "managed-service"` and `PERSONAL_NONFORMAL = "personal-nonformal"`.
- Produces: `SmartBiCliCapabilityProfile.from_json_bytes(data: bytes) -> SmartBiCliCapabilityProfile`, `canonical_bytes() -> bytes`, and read-only `sha256: str`.
- Produces: `load_capability_profile(path: Path, expected_sha256: str) -> SmartBiCliCapabilityProfile` using a stable regular-file read and exact canonical digest check.
- Changes: `SmartBiSettings` removes `approved_tool_version` and `source_encoding`; it adds `capability_profile_path`, `capability_profile_sha256`, `profile_mode`, `profile_root`, and a repr-hidden `account_key`.
- Preserves: executable/root/node/timeout/retry/lease/expiry/digest settings and the three disjoint managed roots.

- [ ] **Step 1: Write failing capability-profile contract tests**

  Add tests for canonical field order and bytes, the five exact capability IDs, canonical digest, duplicate/unknown/missing fields, arbitrary templates/paths/JSON pointers/regexes, invalid UTF-8/BOM, noncanonical JSON, linked/reparse paths, digest mismatch, and a future CLI version string being absent from capability selection.

- [ ] **Step 2: Run the new tests and observe the expected failure**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_capability.py tests/unit/connector/smartbi/test_settings.py -q`

  Expected: FAIL because the capability model and revised settings fields do not exist.

- [ ] **Step 3: Implement the exact closed profile model and checked loader**

  The JSON profile contains only `schemaVersion`, `profileId`, `commandContract`, `resultContract`, `fullExportContract`, `encodingContract`, and `profileContract`. Reject every identifier not in the in-code registry before returning the model.

- [ ] **Step 4: Replace version/encoding/credential settings with profile-binding settings**

  Add `CARDBI_SMARTBI_CAPABILITY_PROFILE`, `CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256`, `CARDBI_SMARTBI_PROFILE_MODE`, `CARDBI_SMARTBI_PROFILE_ROOT`, and `CARDBI_SMARTBI_ACCOUNT_KEY`. Remove username/password/server-URL/tool-version variables from examples and runtime settings without reading a personal default.

- [ ] **Step 5: Run focused tests**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_capability.py tests/unit/connector/smartbi/test_settings.py tests/unit/test_import_boundaries.py -q`

  Expected: PASS.

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/capability.py src/cardbi/connector/smartbi/settings.py src/cardbi/connector/smartbi/__init__.py ops/smartbi/capability-profiles/smartbi-native-query-v1.json tests/unit/connector/smartbi/test_capability.py tests/unit/connector/smartbi/test_settings.py .env.example ops/smartbi/cardbi-extraction.env.example
  git commit -m "feat: add SmartBI capability profile contract"
  ```

### Task 2: Artifact Inspection and Existing Encrypted Profile Binding

**Files:**
- Create: `src/cardbi/connector/smartbi/artifact.py`
- Create: `src/cardbi/connector/smartbi/profile.py`
- Create: `tests/unit/connector/smartbi/test_artifact.py`
- Create: `tests/unit/connector/smartbi/test_profile.py`
- Modify: `src/cardbi/connector/smartbi/credentials.py`
- Modify: `tests/unit/connector/smartbi/test_credentials.py`
- Modify: `src/cardbi/connector/smartbi/runner.py`
- Modify: `tests/unit/connector/smartbi/test_runner.py`

**Interfaces:**
- Consumes: `SmartBiCliCapabilityProfile`, `SmartBiProfileMode`, and revised `SmartBiSettings` from Task 1.
- Produces: immutable `SmartBiArtifactEvidence(executable_sha256, reported_version, capability_profile_id, capability_profile_sha256)` with bounded/control-free UTF-8 version text.
- Produces: `SmartBiArtifactInspector.inspect() -> SmartBiArtifactEvidence`; its injected version reader may run only the held executable's non-business version command.
- Produces: `ExistingCliProfileBinding.hold() -> AbstractContextManager[Path]`; it validates an existing dedicated profile home, ACL/path identity, profile contract, and account-key syntax without opening `config.json`.
- Removes: `SmartBiSecret`, `temporary_cli_home`, and all plaintext profile creation from runtime exports and production construction.

- [ ] **Step 1: Write failing artifact/profile tests**

  Cover exact executable SHA success, executable replacement, oversized/control-character version output, arbitrary future version text, capability digest mismatch, missing profile root, links/reparse points, personal-path fallback, unreadable ACL evidence, profile mutation during hold, account-key redaction, and proof that no test opens or writes `.smartbiaic/config.json`.

- [ ] **Step 2: Run tests to verify the old plaintext path fails the contract**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_artifact.py tests/unit/connector/smartbi/test_profile.py tests/unit/connector/smartbi/test_credentials.py tests/unit/connector/smartbi/test_runner.py -q`

  Expected: FAIL because only temporary legacy credential generation exists.

- [ ] **Step 3: Implement held artifact inspection and profile binding**

  Reuse existing path/handle security primitives where their contracts still apply. Do not retain a compatibility function capable of writing plaintext config; historical evidence replay does not require credential generation.

- [ ] **Step 4: Make the process runner accept the held existing profile home**

  Preserve `shell=False`, bounded output, executable handle/digest verification, sanitized environment, process containment, and cleanup. The environment may point HOME/USERPROFILE to the approved profile home but must not search the real user home.

- [ ] **Step 5: Run focused tests**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_artifact.py tests/unit/connector/smartbi/test_profile.py tests/unit/connector/smartbi/test_credentials.py tests/unit/connector/smartbi/test_runner.py tests/contract/test_smartbi_runner_behavior.py -q`

  Expected: PASS.

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/artifact.py src/cardbi/connector/smartbi/profile.py src/cardbi/connector/smartbi/credentials.py src/cardbi/connector/smartbi/runner.py tests/unit/connector/smartbi/test_artifact.py tests/unit/connector/smartbi/test_profile.py tests/unit/connector/smartbi/test_credentials.py tests/unit/connector/smartbi/test_runner.py tests/contract/test_smartbi_runner_behavior.py
  git commit -m "feat: bind existing encrypted SmartBI profiles"
  ```

### Task 3: Full-Export and Bounded-Probe Command Contracts

**Files:**
- Modify: `src/cardbi/connector/smartbi/command.py`
- Modify: `tests/unit/connector/smartbi/test_command.py`
- Modify: `tests/fixtures/smartbiaic/card_order2_command_contract.json`

**Interfaces:**
- Consumes: `SmartBiCliCapabilityProfile`, `ExistingCliProfileBinding`, and `ExtractionRequest`.
- Produces: `build_card_order2_managed_command(request, settings, output_path, profile_binding) -> SmartBiCommand` with explicit `--account-key <key>` and `--limit 0`.
- Produces: `build_card_order2_probe_command(request, settings, output_path, profile_binding, *, limit: int) -> SmartBiCommand` requiring personal-nonformal mode and `1 <= limit <= 1000`.
- Preserves: a path/account-free `SmartBiCommandIdentity`; account keys and output/profile paths never appear in repr/events.

- [ ] **Step 1: Write failing exact-argv and mode-separation tests**

  Assert one resource ID, three exact parameters, equal ISO dates, one output, one explicit account key, and managed `--limit 0`. Assert omission/duplication/reordering through an unsupported contract, positive managed limits, zero probe limits, hostile IDs/account keys, preview defaults, mismatched dates, and wrong profile modes fail before launch.

- [ ] **Step 2: Run the command tests and observe failure**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_command.py -q`

  Expected: FAIL because the old command omits `--account-key` and `--limit 0` and has no probe contract.

- [ ] **Step 3: Implement both closed command builders**

  Resolve all option names/order from `business-view-query-v1` and `explicit-limit-zero-v1` in code. The JSON profile never supplies argv fragments.

- [ ] **Step 4: Run focused tests**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_command.py tests/contract/test_smartbi_extractor_contract.py -q`

  Expected: PASS.

- [ ] **Step 5: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/command.py tests/unit/connector/smartbi/test_command.py tests/fixtures/smartbiaic/card_order2_command_contract.json
  git commit -m "feat: require explicit SmartBI full export"
  ```

### Task 4: Native Result Normalization Without Version Dispatch

**Files:**
- Create: `src/cardbi/connector/smartbi/native_result.py`
- Create: `tests/unit/connector/smartbi/test_native_result.py`
- Create: `tests/fixtures/smartbiaic/native-ok-data-meta-v1.json`
- Modify: `src/cardbi/connector/smartbi/result.py`
- Modify: `tests/unit/connector/smartbi/test_result.py`
- Modify: `src/cardbi/connector/smartbi/events.py`
- Modify: `tests/unit/connector/smartbi/test_events.py`

**Interfaces:**
- Consumes: `ProcessOutcome`, expected batch/output identity, `SmartBiArtifactEvidence`, exact managed expiry timestamps, and the closed `result_contract` ID.
- Produces: `NormalizedExtractionResult(batch_identity, returned_rows, total_rows, artifact, tool_expires_at, credential_expires_at)`; output identity is verified at the boundary and is not exposed in the result.
- Produces: `normalize_native_result(outcome: ProcessOutcome, expected_batch: BatchIdentity, expected_output: Path, *, artifact: SmartBiArtifactEvidence, tool_expires_at: datetime, credential_expires_at: datetime, result_contract: str, now: datetime, max_result_bytes: int = 65_536) -> NormalizedExtractionResult | SafeExtractionFailure`.
- Preserves: `validate_result_envelope(...)` only for historical synthetic V1 RAW replay; it no longer rejects a version solely because the string is new.

- [ ] **Step 1: Write the failing native contract tests**

  Define `native-ok-data-meta-v1` as successful only when the UTF-8 unique-key JSON has `ok: true`, required `data` output identity/returned-row fields, required `meta.totalRows`, no contradictory error/status, nonnegative exact integers, and the requested held output identity. Safe additive fields are accepted; renamed/missing/duplicate/wrong-type/negative/contradictory/oversized/deep fields and path mismatch return fixed safe codes. A future version string with the same artifact/capability evidence must normalize identically. Mark the checked-in payload as a synthetic contract fixture, never as retained evidence from the deleted 2026-10-13 probe.

- [ ] **Step 2: Run result/event tests and observe failure**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_native_result.py tests/unit/connector/smartbi/test_result.py tests/unit/connector/smartbi/test_events.py -q`

  Expected: FAIL because parsing is bound to the synthetic envelope and version `1.0.0`.

- [ ] **Step 3: Implement the native adapter and remove version allowlists**

  Parser selection uses only the approved result-contract ID. Keep reported version bounded and auditable; never use it in an `if`, registry key, parser lookup, encoding lookup, or retry decision.

- [ ] **Step 4: Preserve safe diagnostics and historical replay behavior**

  Update event validation to accept bounded observed version text and include capability profile ID/digest, while keeping account keys, paths, argv, stdout/stderr, and source data absent.

- [ ] **Step 5: Run focused tests**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_native_result.py tests/unit/connector/smartbi/test_result.py tests/unit/connector/smartbi/test_events.py tests/contract/test_raw_package_contract.py -q`

  Expected: PASS.

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/native_result.py src/cardbi/connector/smartbi/result.py src/cardbi/connector/smartbi/events.py tests/unit/connector/smartbi/test_native_result.py tests/unit/connector/smartbi/test_result.py tests/unit/connector/smartbi/test_events.py tests/fixtures/smartbiaic/native-ok-data-meta-v1.json
  git commit -m "feat: normalize native SmartBI results"
  ```

### Task 5: Strict Encoding Detection and Original-Byte Evidence

**Files:**
- Modify: `src/cardbi/connector/smartbi/encoding.py`
- Modify: `tests/unit/connector/smartbi/test_encoding.py`
- Add fixtures under: `tests/fixtures/card_order2_v1/encoding/`

**Interfaces:**
- Consumes: source path, exact `CARD_ORDER2_COLUMNS`, authoritative total rows, conversion limits, private candidate root, and `exact-card-order2-header-detect-v1`.
- Produces: `canonicalize_smartbi_csv(...) -> CanonicalCsvEvidence`.
- Changes: `CanonicalCsvEvidence` gains exact `source_encoding` in `{"utf-8", "utf-8-sig", "gb18030"}` while retaining source size/SHA and held original/canonical snapshots.
- Retires: production use of `canonicalize_gb18030_csv`; a private compatibility wrapper may remain only while focused callers migrate in the same task.

- [ ] **Step 1: Write failing detector tests**

  Add synthetic strict UTF-8, UTF-8 BOM, and GB18030 files with the exact ordered 29-column header. Add malformed bytes, replacement-only decodes, UTF-16/unknown BOM, wrong/reordered/duplicate header, ambiguous decoder, oversized field/record/file, row-width/count mismatch, source mutation, and output collision cases.

- [ ] **Step 2: Run encoding tests and observe UTF-8 failure**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_encoding.py -q`

  Expected: FAIL because the existing converter always decodes GB18030.

- [ ] **Step 3: Implement deterministic detection before full conversion**

  Apply BOM detection first, otherwise evaluate strict UTF-8 and strict GB18030 against the exact header, require one successful candidate, then parse the full file under existing limits. Hash and hold the stable original snapshot before decoding.

- [ ] **Step 4: Reconcile authoritative total and canonical output**

  Require parsed data rows = native total = returned full-export rows. Emit canonical UTF-8 without BOM and normalized CSV records; retain original bytes unchanged.

- [ ] **Step 5: Run focused tests**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_encoding.py tests/contract/test_card_order2_ingestion.py -q`

  Expected: PASS.

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/encoding.py tests/unit/connector/smartbi/test_encoding.py tests/fixtures/card_order2_v1/encoding
  git commit -m "feat: detect SmartBI CSV encoding strictly"
  ```

### Task 6: SourceEvidenceV2 and Backward-Compatible RAW Verification

**Files:**
- Modify: `src/cardbi/ingestion/raw_manifest.py`
- Modify: `src/cardbi/connector/smartbi/package.py`
- Modify: `src/cardbi/ingestion/raw_verifier.py`
- Modify: `tests/unit/test_raw_manifest.py`
- Modify: `tests/unit/connector/smartbi/test_package.py`
- Modify: `tests/unit/test_raw_verifier_windows.py`
- Modify: `tests/contract/test_raw_package_contract.py`
- Create: `tests/fixtures/raw_package_v2/source-evidence.json`
- Modify: `docs/contracts/raw-package-v1.md`

**Interfaces:**
- Consumes: `NormalizedExtractionResult`, `CanonicalCsvEvidence`, `SmartBiArtifactEvidence`, and `SmartBiCliCapabilityProfile`.
- Produces: frozen `SourceEvidenceV2` with schema version 2, fixed source/digest names, detected encoding, encoding contract ID, source size/SHA, executable SHA, reported version, capability profile ID/SHA, and retention classification.
- Produces: `SourceEvidence = SourceEvidenceV1 | SourceEvidenceV2` and verifier dispatch by exact schema version.
- Preserves: `RawManifestV1`, `data.csv`, `data.csv.sha256`, `COMPLETE`, package path, package immutability, and downstream ingestion inputs.

- [ ] **Step 1: Write failing V1/V2 contract tests**

  Verify exact V2 fields/types, unknown-field rejection, source digest and detected-encoding checks, capability/artifact mismatch, V2 downgrade rejection, immutable bytes, historical V1 fixture replay, and unchanged canonical RAW v1 manifest behavior.

- [ ] **Step 2: Run package/verifier tests and observe failure**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/test_raw_manifest.py tests/unit/connector/smartbi/test_package.py tests/contract/test_raw_package_contract.py tests/unit/test_raw_verifier_windows.py -q`

  Expected: FAIL because only SourceEvidenceV1/GB18030 is accepted.

- [ ] **Step 3: Implement V2 producer and V1/V2 verifier**

  New publication always emits V2. Verification dispatch is closed by `schema_version`; never infer a version from fields or rewrite an existing package.

- [ ] **Step 4: Update the written RAW contract**

  Document that RAW Package Contract v1 is unchanged downstream and source evidence now has a backward-compatible V2 sidecar. Include replay, retention, and downgrade rules.

- [ ] **Step 5: Run focused tests**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/test_raw_manifest.py tests/unit/connector/smartbi/test_package.py tests/contract/test_raw_package_contract.py tests/unit/test_raw_verifier_windows.py tests/contract/test_input_commit_contract.py -q`

  Expected: PASS.

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/ingestion/raw_manifest.py src/cardbi/connector/smartbi/package.py src/cardbi/ingestion/raw_verifier.py tests/unit/test_raw_manifest.py tests/unit/connector/smartbi/test_package.py tests/unit/test_raw_verifier_windows.py tests/contract/test_raw_package_contract.py tests/fixtures/raw_package_v2 docs/contracts/raw-package-v1.md
  git commit -m "feat: add SmartBI source evidence v2"
  ```

### Task 7: Structural Split Between Probe and Managed Extractor

**Files:**
- Create: `src/cardbi/connector/smartbi/probe.py`
- Create: `src/cardbi/operations/smartbi_probe.py`
- Create: `tests/unit/connector/smartbi/test_probe.py`
- Create: `tests/unit/operations/test_smartbi_probe.py`
- Modify: `src/cardbi/connector/smartbi/service.py`
- Modify: `src/cardbi/operations/smartbi_extract.py`
- Modify: `tests/unit/connector/smartbi/test_service.py`
- Modify: `tests/unit/operations/test_smartbi_extract.py`
- Modify: `tests/contract/test_smartbi_extractor_contract.py`
- Modify: `tests/unit/test_import_boundaries.py`

**Interfaces:**
- Consumes: Tasks 1-6 pure capability/artifact/profile/command/result/encoding components.
- Produces: `SmartBiProbeSummary` with only safe state, counts, schema/encoding status, artifact/capability digests, and stable codes.
- Produces: `SmartBiCliProbe.probe(request: ExtractionRequest, *, limit: int) -> SmartBiProbeSummary` with exactly one launch and unconditional temporary-export cleanup.
- Changes: `SmartBiCliExtractor.__init__` consumes managed profile/artifact/capability dependencies and no `SmartBiSecret`; managed extraction still implements `SourceExtractor`.
- Preserves: fencing, ledger, recovery, candidate reservation, no-blind-rerun, immutable publication, and existing `ExtractionResult` boundary.

- [ ] **Step 1: Write failing dependency and effect-isolation tests**

  Assert the probe module imports no SQLAlchemy, ledger, P0, ingestion publisher, warehouse, reporting, API, or web modules; cannot accept managed mode; rejects dates inside the frozen formal P0 range; performs no retry; deletes its output on success/failure/cancel; emits no sensitive values; and cannot return a `PublishedRawPackage`, `ExtractionResult`, or P0 evidence object.

- [ ] **Step 2: Run probe/service tests and observe failure**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_probe.py tests/unit/operations/test_smartbi_probe.py tests/unit/connector/smartbi/test_service.py tests/unit/test_import_boundaries.py -q`

  Expected: FAIL because no probe boundary exists and the extractor still requires plaintext credentials.

- [ ] **Step 3: Implement the nonformal probe with synthetic-only tests**

  The operation requires explicit source alias, institution, date, account reference, positive bounded limit, and personal-nonformal mode. It prints only canonical safe JSON and never stores a RAW artifact.

- [ ] **Step 4: Rewire the managed extractor to the new contracts**

  Resolve and inspect capability/artifact/profile before ledger launch. Pass normalized result and detected encoding to the V2 package publisher. Preserve existing retry semantics outside P0; P0 construction still rejects `max_source_attempts != 1`.

- [ ] **Step 5: Run focused tests**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/connector/smartbi/test_probe.py tests/unit/operations/test_smartbi_probe.py tests/unit/connector/smartbi/test_service.py tests/unit/operations/test_smartbi_extract.py tests/contract/test_smartbi_extractor_contract.py tests/unit/test_import_boundaries.py -q`

  Expected: PASS.

- [ ] **Step 6: Commit**

  ```powershell
  git add src/cardbi/connector/smartbi/probe.py src/cardbi/operations/smartbi_probe.py src/cardbi/connector/smartbi/service.py src/cardbi/operations/smartbi_extract.py tests/unit/connector/smartbi/test_probe.py tests/unit/operations/test_smartbi_probe.py tests/unit/connector/smartbi/test_service.py tests/unit/operations/test_smartbi_extract.py tests/contract/test_smartbi_extractor_contract.py tests/unit/test_import_boundaries.py
  git commit -m "feat: isolate nonformal SmartBI probes"
  ```

### Task 8: Bind Capability/Profile Evidence Into Formal P0 Controls

**Files:**
- Create: `migrations/versions/20261013_10_smartbi_capability_binding.py`
- Modify: `src/cardbi/p0/attestation.py`
- Modify: `src/cardbi/p0/readiness.py`
- Modify: `src/cardbi/p0/coordinator.py`
- Modify: `src/cardbi/p0/repository.py`
- Modify: `src/cardbi/p0/report.py`
- Modify: `src/cardbi/operations/p0_validate.py`
- Modify: `tests/unit/p0/test_attestation.py`
- Modify: `tests/unit/p0/test_readiness.py`
- Modify: `tests/unit/p0/test_coordinator.py`
- Modify: `tests/unit/p0/test_report.py`
- Modify: `tests/integration/mysql/test_migrations.py`
- Modify: `tests/integration/mysql/test_p0_campaign.py`
- Modify: `tests/integration/mysql/test_p0_current_authorization.py`

**Interfaces:**
- Consumes: capability/artifact/profile evidence and the existing frozen P0 campaign identity.
- Changes: `ManagedNodeAttestation` adds capability profile ID/SHA, profile contract, approved profile-root identity/ACL digest, and keeps observed CLI version as opaque audit text.
- Changes: `P0ExecutionIntent` and repository procedures bind capability profile ID/SHA in addition to executable SHA and observed version.
- Produces: readiness approval digest and reports that expose only safe profile/capability identities, never the profile path or account key.
- Preserves: one launch per P0 unit, consumed-effect immutability, manifest binding, registration/recovery, input attachment, and historical report readability.

- [ ] **Step 1: Write failing attestation/readiness/coordinator tests**

  Cover future version acceptance, capability/profile mismatch, missing ACL evidence, personal mode rejection, stale historical attestation rejection for new launch, zero-effect prelaunch rebinding, consumed-effect rebinding refusal, and report redaction.

- [ ] **Step 2: Run pure P0 tests and observe failure**

  Run: `.venv\Scripts\python.exe -m pytest tests/unit/p0/test_attestation.py tests/unit/p0/test_readiness.py tests/unit/p0/test_coordinator.py tests/unit/p0/test_report.py tests/contract/test_p0_operations.py -q`

  Expected: FAIL because formal evidence does not bind the capability/profile contract.

- [ ] **Step 3: Implement the additive MySQL control-plane migration**

  Add nullable historical columns to `p0_execution_intent`, replace the affected stored procedures/views with capability-aware signatures, and require non-null capability/profile evidence for every new intent after the migration cutoff. Implement and test forward migration plus controlled downgrade/restore on representative pre-migration rows. Do not alter ODS/DWD/DWS/ADS business tables or combine this DDL with publication DML.

- [ ] **Step 4: Implement P0 models and services against the migrated contract**

  Bind the same capability-profile SHA through attestation, renewed readiness, intent creation, source evidence attachment, and report projection. A version-only change is accepted when artifact and capability approvals are valid.

- [ ] **Step 5: Test migration and P0 integration on MySQL 8.4**

  Run: `.venv\Scripts\python.exe -m pytest tests/integration/mysql/test_migrations.py tests/integration/mysql/test_p0_campaign.py tests/integration/mysql/test_p0_current_authorization.py -m integration -q`

  Expected: PASS against the dedicated CardBI MySQL 8.4 test instance; unrelated MySQL instances remain untouched.

- [ ] **Step 6: Commit**

  ```powershell
  git add migrations/versions/20261013_10_smartbi_capability_binding.py src/cardbi/p0 src/cardbi/operations/p0_validate.py tests/unit/p0 tests/integration/mysql/test_migrations.py tests/integration/mysql/test_p0_campaign.py tests/integration/mysql/test_p0_current_authorization.py
  git commit -m "feat: bind SmartBI capabilities into P0 evidence"
  ```

### Task 9: Synthetic Native CLI Integration, Recovery, and Operations Docs

**Files:**
- Modify: `tests/fixtures/fake_smartbi_cli.py`
- Modify: `tests/integration/smartbi/harness.py`
- Modify: `tests/integration/smartbi/test_adapter_end_to_end.py`
- Modify: `tests/integration/smartbi/test_failure_recovery.py`
- Modify: `tests/integration/smartbi/test_effect_breaker.py`
- Modify: `tests/integration/smartbi/test_launch_transaction.py`
- Modify: `tests/integration/smartbi/test_gate0.py`
- Modify: `docs/operations/round-2-smartbi-collector.md`
- Modify: `docs/operations/round-3-p0-validation.md`
- Modify: `docs/依赖说明.md`
- Modify: `README.md`

**Interfaces:**
- Consumes: the completed managed extractor, nonformal probe, SourceEvidenceV2, and formal P0 binding.
- Produces: a synthetic fake CLI that validates the encrypted-profile boundary and exact full-export argv and emits `native-ok-data-meta-v1` plus UTF-8/GB18030 fixtures.
- Produces: runbooks for capability approval, executable upgrade, encrypted service-profile provisioning/rotation, personal probe limitations, managed readiness, rollback, and safe failure.

- [ ] **Step 1: Update the fake CLI contract first**

  Make every legacy plaintext-profile invocation, omitted/positive managed limit, wrong account binding, duplicate launch, path escape, and malformed native result fail deterministically before producing a valid package.

- [ ] **Step 2: Run SmartBI integration tests and observe the expected failures**

  Run: `.venv\Scripts\python.exe -m pytest tests/integration/smartbi -m integration -q`

  Expected: FAIL until the harness constructs the new capability/artifact/profile contract.

- [ ] **Step 3: Migrate the harness and integration scenarios**

  Cover UTF-8, UTF-8 BOM, GB18030, zero rows, authoritative-count mismatch, future version, executable/profile drift, package recovery, launch uncertainty, cancellation, and proof that the external fake-source invocation counter never exceeds one for P0 units.

- [ ] **Step 4: Update runbooks and dependency documentation**

  Document that CLI upgrades do not require a code version allowlist; they require artifact approval and an already-supported capability contract. State that current personal CLI validation is nonformal and formal P0 still requires a managed node/service profile.

- [ ] **Step 5: Run SmartBI and P0 integration slices**

  Run: `.venv\Scripts\python.exe -m pytest tests/integration/smartbi tests/integration/p0 -m integration -q`

  Expected: PASS with synthetic fixtures only and no SmartBI network/source request.

- [ ] **Step 6: Commit**

  ```powershell
  git add tests/fixtures/fake_smartbi_cli.py tests/integration/smartbi tests/integration/p0 docs/operations/round-2-smartbi-collector.md docs/operations/round-3-p0-validation.md docs/依赖说明.md README.md
  git commit -m "test: validate version-independent SmartBI adapter"
  ```

### Task 10: Unified Verification and Acceptance Evidence

**Files:**
- Create: `docs/evidence/smartbi-capability-contract-acceptance.md`
- Modify only if verification proves a gap: files owned by Tasks 1-9 and their tests

**Interfaces:**
- Consumes: all completed tasks.
- Produces: redacted acceptance evidence separating software compatibility, nonformal personal probe history, and formal managed-source validation state.

- [ ] **Step 1: Run formatter, lint, typing, and nonintegration tests**

  Run:

  ```powershell
  .venv\Scripts\python.exe -m ruff format --check src tests migrations
  .venv\Scripts\python.exe -m ruff check src tests migrations
  .venv\Scripts\python.exe -m mypy src
  .venv\Scripts\python.exe -m pytest -m "not integration" -q
  ```

  Expected: all commands exit 0.

- [ ] **Step 2: Run the complete MySQL 8.4 integration portfolio**

  Run: `.venv\Scripts\python.exe -m pytest -m integration -q`

  Expected: all integration tests pass against `cardbi-mysql-84` on `127.0.0.1:3307`; no command targets port 3306 or any unrelated MySQL instance.

- [ ] **Step 3: Run reconciliation, contract, and security gates**

  Run:

  ```powershell
  .venv\Scripts\python.exe -m pytest tests/reconciliation tests/contract -q
  .venv\Scripts\python.exe -m cardbi.security.evidence_scan --tracked --evidence-root docs/evidence
  git diff --check
  ```

  Expected: tests pass, scanner reports `clean: true`, and diff check is empty.

- [ ] **Step 4: Perform required independent review**

  Review for version dispatch, plaintext profile remnants, unsafe logging, source retries, V1 replay regression, V2 evidence gaps, migration rollback hazards, and personal/formal dependency leakage. Fix findings through the owning task's TDD loop and rerun affected plus final gates.

- [ ] **Step 5: Write acceptance evidence without making a live source request**

  Record exact commands/results, tested capability IDs, synthetic future-version/native fixtures, V1 replay, V2 package, MySQL migration, one-launch recovery evidence, and security scan. State explicitly that synthetic native fixtures do not prove the installed CLI's exact live result fields, the 2026-10-13 personal probe was not rerun, and neither satisfies formal P0; formal managed validation remains unavailable until its node/service-profile prerequisites exist.

- [ ] **Step 6: Commit**

  ```powershell
  git add docs/evidence/smartbi-capability-contract-acceptance.md
  git commit -m "docs: record SmartBI capability acceptance"
  ```
