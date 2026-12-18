# Wallet CLI budget and bounded single-query collection

> **For agentic workers:** Use subagent-driven-development for the disjoint timeout capability and collector work; coordinate shared native observation changes in the main task.

**Goal:** Resolve the CLI's 30-second request budget without creating or modifying any BI resource, then validate missing wallet days by one merchant at a time.

**Architecture:** Keep the installed executable, login configuration, source SQL and permissions unchanged. Add an explicit Windows child-process execution policy that changes only the ordinary HTTP client construction timeout from 30 to 60 seconds, using a uniquely validated instruction and a bounded, audited register update. Keep scalar count capture separate and unchanged. For the wallet profile only, use one query capped at source-row-budget+1, verify the actual finite native total and full CSV, then use the existing importer.

**Constraints:** No disk binary patch, no authentication/session/expiry/count/result rewriting; no BI resource writes, new SQL, arbitrary RPC or unbounded limit=0. Policy is not an official CLI option and must be disclosed as a local compatibility adapter. Unknown executable layouts fail closed; no version allowlist. Default collection path stays unchanged unless explicitly configured. Preserve existing unresolved tasks and source identities.

## Tasks

- [x] Build and synthetically test a narrow HTTP-timeout instruction locator and context update. Only original 30 seconds to finite 60 seconds is allowed; counts, RIP, other business registers and DR0 must remain intact.
- [x] Extend native observation with an opt-in proof schema covering bounded query limit and timeout-policy receipt, keeping all existing v2 behavior/tests. Reject wrong order, duplicate/missing captures, failed RPC, sentinel count, conflicting JSON/file/process identities or changed executable.
- [x] Add the wallet-only single-query path. Require explicit day, merchant, positive row cap at most1000; query at most cap+1 rows; no separate export; verify source total, row count, CSV and duplicate/scope checks before importing. Failed or unsupported policy must never fall back to an unverified import.
- [x] Review code and run targeted tests, lint/type/build checks appropriate to touched code. Prove timeout changes on a synthetic child context before any source request.
- [x] Execute one controlled 1388/2026-10-23 unit using the original view. Record CLI hash, policy and count proof, source/file/scoped/DB counts and null/zero/no-record states. Stop this view on any error. Only after success proceed with1261/2026-10-23; then other already-confirmed missing days if the cause is actually resolved and budgets hold.
- [x] Reconcile local MySQL, preserve old queue states and report truthful coverage. No report publication over a failed or incomplete batch.

Ruling: a metadata-only real-child diagnostic demonstrated two different HTTP client constructors, each selecting original30 seconds. Permit up to4 distinct constructors before the single original count, with individual receipts; reject same-instance repeats, non30 inputs, construction after count or excess instances. No result/count register is rewritten.

Outcome: user explicitly approved isolated recovery despite unknown old server state. After local wallet concurrency cleared,10 daily merchant units completed with13 new source fact rows. Both specified merchants now cover14/14 days; global config, CLI disk image and old wallet queue remain unchanged.202 offline tests and Ruff passed; see `docs/operations/wallet-cli-budget-compatibility-20261120.md`.

## Review focus

The register update must be at the HTTP timeout store, never the RPC result. The new path must not accidentally convert a truncated bounded query into a complete export. Failed client execution never proves upstream idle. No global config or other project's process is changed. A longer client wait is not a source SQL optimization; remaining slow-source work remains visible and bounded.
