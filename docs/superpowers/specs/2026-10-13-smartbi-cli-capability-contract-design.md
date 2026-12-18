# CardBI SmartBI CLI Capability Contract Design

**Date:** 2026-10-13

**Status:** Approved 2026-10-13

**Affected scope:** Round 2 SmartBI acquisition adapter, RAW source evidence, Round 3 readiness

**Unaffected scope:** transaction semantics, DWD/DWS/ADS metrics, APIs, pages, reports, exports

## 1. Objective

CardBI must continue to use the locally supplied read-only SmartBI CLI while allowing that CLI to
upgrade without requiring a CardBI code change merely because its version string changed. CardBI
therefore gates acquisition on an explicit capability contract and an approved executable
identity, not on a hard-coded version allowlist.

The design also separates a personal-profile functional probe from formal managed acquisition.
The probe can establish whether the currently logged-in CLI can discover the view, accept the
required parameters, produce a structurally valid export, and satisfy source security gates. It
cannot register or consume a formal P0 unit, publish a RAW package, write an ODS input, advance a
checkpoint, build a snapshot, or publish a report.

Formal production acquisition remains subject to ADR-0001: it runs under a managed service
identity with an approved encrypted CLI profile, fixed artifact identity, controlled directories,
readiness evidence, and explicit operator approval.

## 2. Evidence that triggered the amendment

One user-authorized nonformal probe was executed on 2026-10-13 with the installed SmartBI CLI. It
used `刷卡交易订单2`, institution `101590000109`, business date `2026-08-08`, and a one-row limit,
outside the frozen formal P0 period of 2026-08-01 through 2026-08-07.

The probe established only the following facts:

- the personal CLI session could access the target resource by ID;
- the institution, start-date, and end-date parameters were present;
- one query produced one CSV row with the exact 29-column `card_order2.v1` schema;
- the source file was strict UTF-8 without a BOM, not GB18030;
- institution/date coverage and prohibited-PAN hard gates passed for the returned row;
- the native CLI result used an `ok/data/meta` envelope rather than CardBI's synthetic
  `schemaVersion/batch/rows/tool/credential` envelope;
- the current CLI creates encrypted profiles, while the existing adapter hand-builds a legacy
  plaintext profile representation.

The probe CSV and temporary directory were deleted. It was not retained as RAW evidence and makes
no statement about full-day completeness, deduplication totals, production readiness, or report
availability. It must never be imported into the formal campaign.

## 3. Current incompatibilities

The existing managed adapter contains four assumptions that are not valid for a continuously
upgraded CLI:

1. result and health models reject every tool version except `1.0.0`;
2. source conversion always decodes GB18030;
3. result parsing expects a CardBI-specific envelope from the executable;
4. temporary credential setup writes a legacy config file instead of consuming a CLI-created
   encrypted profile.

There is also a completeness risk in treating command defaults as stable. The current v2.2.0 help
states that `businessView query` defaults to a ten-row preview and uses `--limit 0` for an unlimited
export. Formal acquisition cannot omit the explicit full-export capability and then infer that a
returned file represents the whole business day.

## 4. Design principles

- **Versions are evidence, not feature gates.** Record the reported version as bounded opaque text,
  but do not compare it with a source-code allowlist.
- **Capabilities are explicit.** CardBI supports named, versioned capability contracts whose
  semantics are covered by tests. A new executable may reuse an existing capability contract
  without a code change.
- **Artifact identity remains exact.** Managed deployment still approves an executable path and
  SHA-256. Changing the file requires a new operational approval even when its capabilities remain
  compatible.
- **Unknown semantics fail closed.** A changed result shape, missing authoritative count, changed
  full-export control, unknown encoding, or profile boundary cannot be guessed.
- **RAW remains original.** Preserve source bytes unchanged; canonical CSV remains strict UTF-8.
- **Personal validation cannot publish.** The nonformal probe and managed extraction paths share
  low-level parsers but not effectful publishers, ledgers, database roles, or report operations.
- **One source request stays one request.** Probe and P0 coordinators record an intent before
  launch and never repeat a source call merely to obtain a preferred result.

## 5. Capability profile

Introduce a strict, non-secret `SmartBiCliCapabilityProfile` loaded from an approved JSON document.
It identifies semantics supported by CardBI rather than a CLI release number. The first profile is
`smartbi-native-query-v1` and contains only closed identifiers:

```json
{
  "schemaVersion": 1,
  "profileId": "smartbi-native-query-v1",
  "commandContract": "business-view-query-v1",
  "resultContract": "native-ok-data-meta-v1",
  "fullExportContract": "explicit-limit-zero-v1",
  "encodingContract": "exact-card-order2-header-detect-v1",
  "profileContract": "cli-existing-encrypted-profile-v1"
}
```

The document contains no arbitrary command template, path, account, URL, credential, JSON pointer,
or regular expression. Every identifier resolves through a closed CardBI registry to tested code.
This prevents an attacker or misconfiguration from injecting arguments or redefining row-count
semantics through configuration.

For managed acquisition, the capability profile's canonical SHA-256 is included in attestation,
readiness approval, execution intent, attempt evidence, and RAW source evidence. The executable
path, executable SHA-256, reported version, and capability-profile SHA-256 are separate facts.

A CLI upgrade therefore follows this rule:

- same capability behavior: approve the new artifact SHA-256 and observed version; no CardBI code
  change;
- additive native fields with unchanged required semantics: accepted by the same result contract;
- changed command, count, output, profile, or encoding semantics: add and test a new capability
  contract before use; do not branch on the reported version.

## 6. Component boundaries

### 6.1 Artifact and capability inspection

`SmartBiArtifactInspector` verifies the held executable identity, bounded reported version text,
and approved capability-profile digest. It may call non-business commands such as `--version` or
`self version`, but version output is informational. Help text is not used as machine-authoritative
proof because prose and localization are unstable.

Managed readiness binds the executable SHA-256 and capability profile approved by the operator.
The personal probe records them locally as nonformal observations only.

### 6.2 Profile binding

CardBI no longer parses, decrypts, copies, or hand-builds SmartBI configuration files.

- `personal-nonformal`: binds an existing user profile and explicit account key for the probe only.
  The profile path is never emitted in logs or reports. This mode has no publisher, formal ledger,
  ingestion repository, or report credentials.
- `managed-service`: binds a CLI-created encrypted profile owned by the approved service account.
  Provisioning and credential rotation occur outside the extraction process under the operations
  runbook. The directory is dedicated, ACL-restricted, link/reparse-free, and included in the
  managed-node baseline.

The extraction process receives an approved profile root and account key. It never receives a
password in argv, writes plaintext credentials, falls back to a personal profile, or searches the
user home directory.

### 6.3 Command contract

`business-view-query-v1` constructs the command from the closed source registry and immutable batch
identity. It supplies exactly one resource, one institution, and equal start/end dates. Formal
extraction uses `explicit-limit-zero-v1` and always requests the CLI's full-export mode explicitly;
it never relies on a preview default.

The output path is an exclusive, run-scoped file below the held staging workspace. Account key,
resource, parameter names, full-export control, and output control are emitted as separate argv
elements with `shell=False`. No secret enters argv. The safe command identity excludes paths,
account keys, source parameter values beyond approved aliases, and complete command text.

The nonformal probe may use a positive bounded limit, but its intent records `effectClass` as
`nonformal_probe`; such a result is structurally incapable of satisfying a formal extraction or
RAW publication interface.

### 6.4 Native result normalization

`SmartBiNativeResultAdapter` translates the native CLI result to an internal
`NormalizedExtractionResult`. Selection is based on the approved result-contract identifier and
validated response structure, never the CLI version.

`native-ok-data-meta-v1` requires:

- strict UTF-8 JSON with unique object keys and bounded size/depth;
- a successful native status;
- a returned output identity consistent with the exclusively created requested output;
- nonnegative authoritative returned-row and total-row counts;
- equality between the authoritative total and the parsed full-export row count;
- no contradictory error/status fields.

Unknown additional fields may be ignored only after required fields are projected and validated.
Missing, duplicated, differently typed, contradictory, or semantically unavailable required fields
produce a safe terminal contract error. If the CLI cannot supply an authoritative total-row value,
the full extraction is incomplete by definition and cannot publish a RAW package.

Reported tool version and expiry fields are not trusted as completeness evidence. Version is read
from the held artifact for audit. Tool and credential expiry come from managed attestation; when the
CLI also reports them, exact agreement is required.

### 6.5 Encoding and canonicalization

Replace the GB18030-only converter with `canonicalize_smartbi_csv`. It acquires and hashes a stable
source snapshot before decoding. Detection is deterministic:

1. inspect a BOM when present and select only a supported Unicode decoder;
2. otherwise attempt strict UTF-8 and require the exact ordered 29-column header;
3. otherwise attempt strict GB18030 and require the same exact header;
4. require exactly one successful decoder; zero or multiple candidates fail closed.

Detection never accepts replacement characters, locale defaults, fuzzy headers, reordered columns,
or a value supplied by the CLI result. After a decoder is selected, the entire CSV is parsed under
existing byte/field/record/column limits. Parsed rows must equal the authoritative native total.

The original source export is retained byte-for-byte with source size, SHA-256, and detected
encoding. Canonical `data.csv` is UTF-8 without BOM with normalized CSV records. Prohibited-card,
institution, business-date, row-width, and schema gates remain unchanged.

### 6.6 RAW source evidence contract

Canonical RAW Package Contract v1 remains the downstream ingestion boundary: `data.csv`, manifest,
hash, status, columns, and row count do not change.

The source-export sidecar gains `SourceEvidenceV2`:

- `schema_version = 2`;
- immutable source file and digest names;
- detected normalized encoding identifier;
- encoding-detector contract ID;
- source size and SHA-256;
- executable SHA-256, bounded reported version, capability-profile ID and SHA-256;
- retention classification.

The verifier accepts existing `SourceEvidenceV1` GB18030 packages and new V2 packages. It never
rewrites an existing package. A V2 producer cannot downgrade itself to V1. Downstream ingestion
continues to consume only verified canonical `data.csv`, so no ODS/DWD/DWS/ADS migration is needed.

### 6.7 Probe and managed-extraction separation

`SmartBiCliProbe` and `SmartBiCliExtractor` share artifact inspection, capability resolution,
command construction, native result normalization, and CSV validation.

`SmartBiCliProbe`:

- requires `personal-nonformal` mode;
- permits one explicit bounded unit outside the frozen formal P0 scope;
- records a local safe summary only;
- does not import publisher, ledger, P0 repository, MySQL engine, ingestion, warehouse, or
  reporting modules;
- deletes its temporary export after validation;
- has no automatic source retry.

`SmartBiCliExtractor`:

- requires `managed-service` mode and successful renewed readiness;
- requires the full-export contract and an authoritative count;
- preserves existing ledger, fencing, package recovery, and no-blind-rerun behavior;
- may publish only a complete immutable RAW package under an approved formal intent.

The frozen P0 campaign permits one formal source launch per unit and has no automatic source
retry. Outside P0, a scheduler may retain the existing bounded retry policy only for a classified
failure that proves no source effect occurred; an unknown effect, produced output, or contradictory
evidence always enters recovery instead of launching the source again.

Type and constructor boundaries make the effect separation structural. A boolean checked only at
the final publication line is insufficient.

## 7. Data flow

```text
approved artifact + capability profile + profile binding
                         |
                         v
                 closed argv construction
                         |
                         v
              one fenced native CLI process
                         |
             +-----------+------------+
             |                        |
             v                        v
   native JSON normalization   stable source snapshot
             |                        |
             +-----------+------------+
                         v
       count + schema + encoding + security reconciliation
                         |
             +-----------+------------+
             |                        |
             v                        v
   nonformal safe summary      immutable RAW package V1
   (no DB/publication)         + SourceEvidenceV2
```

No downstream metric, API, page, HTML, PDF, or CSV export reads a native CLI response directly.

## 8. Failure behavior

The following are terminal and nonretryable for the current source attempt:

- unknown capability profile or digest mismatch;
- executable identity drift;
- profile mode or ACL mismatch;
- native JSON schema/semantic mismatch;
- missing authoritative total, partial preview, or count disagreement;
- output-path identity mismatch or source-file mutation;
- unknown/ambiguous encoding or schema mismatch;
- prohibited card data, institution mismatch, or business-date mismatch.

Errors expose only stable codes. Native stdout/stderr, profile/account values, paths, arguments,
rows, PAN-like values, authorization values, and credentials are never logged. An unknown process
or publication outcome enters evidence recovery; it does not trigger another source launch.

## 9. Configuration and attestation impact

Remove version allowlists and legacy username/password profile generation. Add validated settings
for:

- capability-profile path and SHA-256;
- profile mode;
- approved existing profile root;
- account-key reference, redacted from events;
- executable path and SHA-256;
- managed tool/credential expiry observations.

The reported version remains required bounded audit text but accepts future versions without a
source-code change. Formal attestation is revised to bind the capability profile and encrypted
profile identity/ACL evidence. Existing canonical attestations remain readable as historical
evidence but are not eligible for new executions after the migration cutoff.

No real `.env`, profile, password, server URL, or account key enters source control. Environment
examples contain names and placeholders only.

## 10. Compatibility and migration

Implementation proceeds without rewriting historical evidence:

1. add capability, native-result, profile-binding, and source-evidence V2 models beside existing
   types;
2. make verifier/ingestion read V1 and V2 source evidence;
3. add native v2-style adapter behavior behind the capability registry;
4. add the nonformal probe entry point with structural no-publication dependencies;
5. update managed readiness/attestation and operations docs;
6. switch future managed executions to V2 source evidence after all gates pass;
7. retain V1 package replay support for historical RAW packages.

No MySQL business table or report snapshot migration is required. A P0 campaign with any consumed
formal source effect is never silently rebound to a new capability profile. Before the first formal
launch, readiness must prove zero effect and bind the revised manifest/attestation. After a launch,
any capability change follows the existing safe-stop and explicit continuation policy.

## 11. Testing strategy

Implementation uses TDD. Automated tests use synthetic CLI fixtures and never contact SmartBI.

Required tests include:

- arbitrary future version strings with the same approved capabilities are accepted;
- version changes alone do not select a parser, encoding, command, or profile strategy;
- executable and capability-profile SHA drift fail closed;
- native required fields normalize while safe additive fields do not break compatibility;
- missing/renamed/duplicated/contradictory fields fail with fixed safe codes;
- full-export control is explicit and preview output cannot publish;
- authoritative total, parsed rows, and manifest rows must be equal;
- strict UTF-8, UTF-8 BOM, and GB18030 fixtures normalize correctly;
- malformed, replacement-decoded, wrong-header, ambiguous, oversized, and mutated inputs fail;
- SourceEvidenceV1 remains verifiable and V2 is immutable and fully bound;
- personal mode can run only the probe and cannot construct formal/P0/package/database effects;
- managed mode cannot fall back to a personal profile or plaintext credential construction;
- unknown outcome and package recovery never cause a second source launch;
- logs/events/exceptions remain free of account keys, profile paths, argv, native diagnostics, and
  source data;
- Windows ACL/reparse/handle behavior and real MySQL ledger recovery remain covered;
- full repository formatting, lint, strict typing, unit/contract/integration/reconciliation,
  migration, security scan, and diff checks pass before acceptance.

The implementation acceptance run does not repeat the 2026-10-13 live probe. A later real source
validation requires a separately approved new nonformal unit or the formal P0 readiness process.

## 12. Operational rollout and rollback

For a CLI upgrade, operations stage the new executable, calculate its SHA-256, run offline contract
tests against recorded/synthetic fixtures, bind an existing approved capability profile, provision
or refresh the encrypted service profile, capture a new host baseline, and obtain operator
approval. No production source request is used as an exploratory compatibility test.

Rollback selects the previously approved executable, capability profile, and encrypted profile as
one coherent deployment identity. It does not rewrite RAW packages, delete source evidence, move a
checkpoint backward, retry an unknown source effect, or restore plaintext/personal production
authentication.

If no compatible capability contract exists, acquisition is unavailable while the last published
report snapshot remains readable. CardBI does not guess its way through an upgrade.

## 13. Documentation and acceptance artifacts

Implementation must update:

- ADR-0002;
- RAW package/source-evidence contract documentation;
- Round 2 collector and Round 3 P0 runbooks;
- dependency and environment documentation;
- acceptance evidence distinguishing personal probe, synthetic compatibility tests, and formal
  managed execution.

The final acceptance report must state that CLI versions are not code-gated, identify the tested
capability contracts, prove both legacy RAW replay and current native compatibility, and preserve
the distinction between software completion and formal managed-source validation.
