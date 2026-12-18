# SmartBI capability-contract acceptance

Status: SOFTWARE VERIFICATION COMPLETE WITH EXPLICIT EXCLUSIONS — not formal P0 or production-readiness approval.
Updated: 2026-10-17 (Asia/Shanghai).

## Final acceptance summary

Implementation through local commit `844376e` completes the approved version-independent CLI adapter software scope. CLI release strings are bounded opaque audit values, not an allowlist; executable/capability/encrypted-profile approvals remain mandatory for managed collection. This does not complete managed-source rollout or the broader production acceptance programme.

| Final gate | Observed result | Interpretation |
| --- | --- | --- |
| Nonintegration at `8e90fb8` | 3,097 passed, 26 skipped, 703 deselected in 164.45 seconds | Complete nonintegration run before the final two-test-file-only correction |
| Final affected contract file at `844376e` | 95 passed in 17.46 seconds | Includes the added exact-query parameter regression; no production changes after the full run |
| Collected integration portfolio | 703 cases: 702 passed, 1 safety skip, 0 failed, 0 missing | Combined observed partitions plus targeted corrected-case reruns, NOT a single all-green invocation |
| Full repaired SQL preflight file | 139 passed in 110.73 seconds | Exact production predicates and result framing retained |
| Affected SQL families and disposable installation | 47 passed, 1 safety skip, 1 fixture failure in 749.41 seconds | The sole residual query-plan fixture was then corrected and separately passed in 42.41 seconds |
| Separate reconciliation/contract at `5010acf` | 291 passed, 11 skipped in 82.48 seconds | Subsequent grant/fixture changes validated by their own focused gates and the complete nonintegration run |
| Final static checks | 259 files formatted; lint clean; mypy clean across 118 source files; diff check clean | No new business metrics or report semantics |
| Final evidence/secret scan | 348 files scanned, `clean: true` | Run again after completing this document |
| Independent reviews | Whole implementation and scoped remediation reviews completed; final grant-boundary and fixture delta review PASS, no remaining findings in that delta | Review does not substitute for actual SQL execution |

Final query-plan repair changes tests only: the six V2 capability/profile routine parameters are bound from the exact managed binding. Production SQL, BINARY/UNHEX/null-safe comparisons, index names, seeded volume and plan assertions remain unchanged. Offline regression checks the full bind set and reversible projection of the authored SQL.

The integration coverage inventory starts from native collection of all 703 cases, seeds the 204 earlier observed passing cases, then overlays chronological JUnit results and corrected-case reruns. The final inventory is `passed=702, failed=0, skipped=1, missing=0, pending_reports=[]`. Earlier failures below are diagnostic history superseded by these targeted passing reruns, not extra passing cases. Durable logs, JUnit and the inventory helper remain in the ignored plan workspace; they are not required runtime assets.

Temporary `GRANT OPTION` was revoked after the final SQL case. `SHOW GRANTS` confirms ordinary `cardbi_test.*` privileges without grant option and the original `mysql.procs_priv` SELECT only. The permanent initializer no longer grants test-account delegation; post-migration convergence restores the original restricted migration-role boundary. Actual disposable empty-install coverage passed. No existing development credential was overwritten.

The sandbox-default temporary directory failed fixture creation on an additional final contract invocation (83 passes, 12 setup errors). The complete file was rerun with a unique authorized system TEMP/TMP directory and passed all 95 cases. This setup diagnostic is not counted as product failure or passing acceptance. Host-dependent link skips remain skips; large-field downstream replay is still fail-closed and is not claimed as maximum-field end-to-end support.

## Scope

The approved design replaces CLI release allowlists with tested capability contracts. Managed collection binds an executable SHA-256, capability-profile SHA-256 and an existing encrypted service profile. Native result parsing, strict CSV detection and SourceEvidenceV2 feed the existing canonical RAW v1 boundary. Historical V1 evidence remains readable.

Supported closed identifiers:

- `business-view-query-v1`
- `native-ok-data-meta-v1`
- `explicit-limit-zero-v1`
- `exact-card-order2-header-detect-v1`
- `cli-existing-encrypted-profile-v1`

Managed export explicitly requests `--limit 0`; returned, authoritative total and parsed rows must agree. Original bytes remain unchanged, with detected `utf-8`, `utf-8-sig` or `gb18030` recorded separately from canonical UTF-8 CSV. The output object remains held through snapshot acquisition.

Personal probing has a separate dependency and result boundary. It is bounded, nonformal, single-launch, cleans temporary exports, and cannot publish RAW, consume P0 authority, write business tables or publish reports. The frozen formal campaign interval is excluded from probing.

## Diagnostic and intermediate verification history

| Check | Observed evidence | Limit |
| --- | --- | --- |
| Task 5 strict detection | 146 focused passes and 3 fixture-delta passes; independent review PASS | Synthetic inputs |
| Task 6 V1/V2 RAW | 174 passed, 15 platform skips in authorized temporary environment; independent review PASS | Skipped OS behavior not verified |
| Task 7 managed/probe cutover | 110 focused passes plus 17 subsequent delta passes | Synthetic ledger/source |
| Output-to-snapshot identity repair | 228 covering passes, 4 refined replacement regressions; independent re-review PASS | Windows execution; no POSIX execution claim |
| P0 control-plane implementation | 680 pure passes, 17 deployment checks | SQL acceptance and review remediation pending |
| Synthetic native CLI | 34 local process/normalization/publication passes | MySQL recovery portfolio pending |
| Nonintegration audit | 2950 passed, 26 skipped, one runbook-contract failure subsequently repaired; repaired contract file 6 passed | Not a final all-green run |
| CSV-limit and fixture cleanup | 286 passed, 2 skipped; scanner tests 72 passed, 1 skipped | Separate downstream large-field reader limitation remains under review |
| Real MySQL first diagnostic slice | 43 passed before a historical-role fixture failed | Incomplete; not accepted |
| Unified nonintegration baseline (`c74b6e0` plus formatting) | 2,976 passed, 26 skipped, 701 deselected in 130.95 seconds | Subsequent empty-journal fix requires focused delta validation |
| Global static/security baseline | Ruff lint passed; mypy passed for 118 source files; security scanner clean across 346 files | Final delta gates pending |
| Separate reconciliation/contract gate | 223 passed, 11 skipped in 57.90 seconds | No MySQL or live source acceptance implied |
| Dedicated MySQL revision10 diagnostic | 13 passed, 1 failed in 399.41 seconds | Temporary-table preflight fixture failed with MySQL 1137 before its expected assertion; not a complete SQL acceptance |
| SmartBI/P0 real-MySQL diagnostic | 94 passed, 1 setup error in 305.39 seconds | Legacy input fixture omitted V2 intent binding; remaining portfolio not yet accepted |
| MySQL/persistence/warehouse first partition | 110 passed, 1 failed in 2,360.84 seconds | Current-head assertion still expected revision09 rather than revision10; subsequent cases not run |
| Final nonintegration (`5010acf`) | 3,056 passed, 26 skipped, 703 deselected in 133.76 seconds | Integration cases intentionally handled separately; existing platform skips remain |
| Final static/security (`5010acf`) | 258 files formatted; lint passed; 118 source files type-clean; 347 files scanned clean; diff check clean | No live-source or production-readiness claim |
| Repaired P0/input/launch/inventory SQL | 22 passed in a 23-case diagnostic; one current projection-reader mismatch subsequently corrected | That last case remains in final integration continuation |
| Repaired pending-journal SQL | All 10 positive/negative cases passed in 3.98 seconds | Statement-local synthetic metadata; exact production decision expression retained |
| Final separate reconciliation/contract (`5010acf`) | 291 passed, 11 skipped in 82.48 seconds | Existing platform skips reported, not counted as passes |
| Complete remaining SQL partition (`5010acf`) | 343 passed, 124 failed, 1 safety skip, 11 deselected in 5,694.73 seconds | Not accepted; 105 failures share one temporary-catalog fixture error; remaining failures include fixture migration and actual grant-boundary defects |
| Ordinary test-identity baseline | 1 passed after revocation, 1.09 seconds | The prior failure while temporary delegation was active is not an ordinary-baseline failure |

The final summary above supersedes pending statements in this chronological history. No custom operation-to-skip hook is accepted as full-suite evidence. Platform skips and deselected integration cases are reported separately.

Commands observed for the latest baseline:

```powershell
.venv/Scripts/python.exe -m ruff check .
.venv/Scripts/python.exe -m mypy src/cardbi
.venv/Scripts/python.exe -m cardbi.security.evidence_scan --tracked --evidence-root docs/evidence
.venv/Scripts/python.exe -m pytest -m 'not integration' -q --tb=short --basetemp <isolated-system-temp>/pytest
.venv/Scripts/python.exe -m pytest tests/reconciliation tests/contract -q --tb=short --basetemp <isolated-system-temp>/pytest
```

Final delta commands (PowerShell, project root; system TEMP/TMP and `PYTHONUTF8=1` configured for pytest):

```powershell
.venv/Scripts/python.exe -m ruff format --check .
.venv/Scripts/python.exe -m ruff check .
.venv/Scripts/python.exe -m mypy src
.venv/Scripts/python.exe -m pytest tests/contract/test_smartbi_current_windows_workflow.py -q --tb=short --basetemp <unique-system-temp>/pytest --junitxml <plan-workspace>/final-query-contract.xml
& <plan-workspace>/verify-isolated-mysql.ps1 -TestPaths 'tests/integration/mysql/test_query_plans.py::test_p0_campaign_evidence_lookups_use_bounded_named_indexes'
& <plan-workspace>/verify-isolated-mysql.ps1 -TestPaths 'tests/integration/mysql/test_privileges.py::test_test_account_identity_is_exact'
& <plan-workspace>/summarize-sql-coverage.ps1
.venv/Scripts/python.exe -m cardbi.security.evidence_scan --tracked --evidence-root docs/evidence
git diff --check
```

`<plan-workspace>` denotes `.superpowers/sdd/2026-10-13-version-independent-smartbi-cli-adapter`. The serial MySQL helper validates the dedicated endpoint/schema, loads configuration without printing secrets, and revokes temporary delegation in `finally`. The ordinary identity case ran outside that grant window and passed in 0.69 seconds. Final SQL JUnit suffixes are `bad835c4e96c49708dc40185262110e7` (query) and `f177f7e550c644189d55f702993a2621` (ordinary identity). An earlier mistyped identity node selected no tests and is not counted as evidence.

The last command ran with `TEMP` and `TMP` set to a newly created isolated system temporary directory and `PYTHONUTF8=1`. The sandbox-default temporary directory failed fixture creation before application code; that diagnostic run was stopped and is not counted as product validation. The authorized run added no skip hooks and made no live SmartBI requests.

The next SQL diagnostic exposed a missing delegation privilege when restoring stored-routine grants. Automatic permission review rejected the initial persistent privilege extension; it was not executed or bypassed. After the scope and delegation risk were explained, the user explicitly authorized a temporary `GRANT OPTION` on `cardbi_test.*` on 2026-10-16. Before the change, read-only inspection recorded all ordinary privileges on that schema and metadata SELECT, without grant option. The authorized serial test batch uses a `finally` block to revoke the added grant option and show the resulting grants; revocation results must be recorded before acceptance. Other schemas and instances are outside the authorization.

The first authorized batch's `finally` block completed successfully: `SHOW GRANTS` again showed the original schema privileges without `GRANT OPTION` and the existing metadata SELECT. Its 13 passing cases cover the empty-journal creation interruption, routine grant/recipient/option preservation across upgrade and downgrade interruptions, stale-worker fencing after rebind, zero-effect opaque-version rebind, consumed-attempt refusal and intent-binding mismatch. The failed pending-journal preflight fixture remains open; its failure is not reported as a pass.

The SmartBI/P0 diagnostic also revoked the temporary grant option successfully. Its setup error occurred when an older synthetic input fixture omitted `managed_binding` while attaching evidence to a new V2 intent; the production equality check rejected the mismatch. This is a fixture migration gap, not permission to weaken current execution evidence. No further source request was made to repair it.

The 110-pass partition also completed its revocation successfully. A subsequent process was lost during a host out-of-memory interruption and supplies no passing evidence. Before resumption, read-only checks found no orphan CardBI pytest processes or test-database connections; explicit revocation again confirmed the original grant baseline. Remaining runs now persist per-case logs and JUnit results in the ignored review workspace. The observed database server is MySQL 8.4.11, `utf8mb4`, strict SQL mode.

## Evidence boundaries

All automated source interactions use synthetic fixtures or local fake executables. The synthetic `ok/data/meta` result fixture is a software contract example; it does not prove the installed CLI's exact live result fields.

The 2026-10-13 personal probe was not repeated. Its temporary export was not retained as formal RAW and is not imported into P0. No new SmartBI business query is part of this acceptance run.

Formal managed-source validation remains unavailable until the managed node, service identity, CLI-created encrypted profile, approved artifact/capability baseline, current readiness and explicit operator approval exist. Software verification does not grant that authority. The previously published report remains the read path when acquisition fails.

Transactional MySQL tests use the dedicated `cardbi-mysql-84` endpoint `127.0.0.1:3307` and disposable `cardbi_test` schema. Account-metadata reads and negative privilege checks remain confined to this CardBI instance. The existing-development runtime-grants test is explicitly skipped before execution to prevent synthetic-password overwrite. Empty-install coverage uses a newly created `cardbi-empty-<random>` container and volume, a random loopback port, synthetic credentials and its own schema; its test owns cleanup. No unrelated instance, host port 3306 or production dataset is in scope.

## Closed remediation and remaining rollout prerequisites

- Closed: failed SQL families, V2 fixture migration, current schema/role inventories, statement-local synthetic catalog relations and exact-query projection. Preserve original predicates and historical08 checks.
- Closed: permanent test-account delegation removed; controlled migration window closes on convergence; independent grant-boundary review and real SQL revalidation passed. Every temporary test delegation window was revoked.
- Excluded: existing-development runtime-password/convergence test, to avoid credential overwrite. Disposable fresh installation was tested instead.
- Remaining external rollout: approved managed node/service identity, existing CLI-encrypted profile, artifact/capability approval, current readiness and explicit formal operator approval. No live source request was made to close these prerequisites.
- Retained limitations: host-dependent link skips and downstream large-field fail-closed replay boundary. These are not silently counted as verified capabilities.
