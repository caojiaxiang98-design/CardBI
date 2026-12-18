# ADR-0002: Version-Independent SmartBI CLI Capability Contract

**Status: Accepted 2026-10-13**

## Context

ADR-0001 established SmartBI CLI as the approved read-only source behind a managed acquisition and
immutable RAW boundary. The Round 2 implementation then embedded assumptions from its synthetic
CLI fixture: tool version `1.0.0`, GB18030 source bytes, a CardBI-specific result envelope, and a
hand-built legacy profile.

A user-authorized nonformal probe against the installed CLI on 2026-10-13 showed that the target
view and parameters remain usable, but the current native CLI produces strict UTF-8 CSV, returns an
`ok/data/meta` result, and manages encrypted profiles. The CLI is expected to upgrade repeatedly.
Hard-coding each new version would confuse release identity with behavioral compatibility and
require unnecessary CardBI releases.

## Decision

- CardBI will not maintain a CLI version allowlist. The reported version is bounded opaque audit evidence
  only.
- Managed deployments still approve and attest the exact executable path and SHA-256. Artifact
  changes require operational approval, not necessarily application code changes.
- CardBI will use closed, versioned capability profiles for command grammar, native-result
  semantics, explicit full export, encoding detection, and encrypted-profile binding.
- The initial profile is `smartbi-native-query-v1`, binding `business-view-query-v1`,
  `native-ok-data-meta-v1`, `explicit-limit-zero-v1`, `exact-card-order2-header-detect-v1`, and
  `cli-existing-encrypted-profile-v1`. Its canonical SHA-256 is approved separately from the
  executable identity and binds attestation, renewed readiness, intent, attempt, and RAW evidence.
- Parser/behavior selection uses the approved capability-profile ID and validated response
  structure, never the CLI version.
- Additive native response fields may be ignored after required semantics are projected. Missing
  or changed required semantics fail closed.
- Formal extraction explicitly requests full export with `--limit 0` and requires authoritative total rows to equal
  parsed and packaged rows. Preview defaults never qualify as complete batches.
- Source encoding is selected by strict decoding plus the exact ordered source schema, not by CLI
  version. UTF-8, UTF-8 BOM, and GB18030 require one exact ordered 29-column-header decoder match;
  unknown/ambiguous encoding fails closed. Original bytes are retained; canonical CSV remains UTF-8 without BOM.
- CardBI will not read, create, parse, copy, or decrypt SmartBI config files. Personal functional probes
  bind an existing profile but have no publication capabilities. Formal extraction binds a
  CLI-created encrypted profile owned by the approved service account.
- Extraction receives an existing profile root and explicit account reference only. Operations
  provisions/rotates that encrypted service profile outside extraction using approved CLI procedures;
  CardBI does not receive a password to build a profile or fall back to a personal session.
- Frozen P0 permits one formal source launch per unit and no automatic source retry. Unknown effect,
  produced output, or contradictory evidence enters recovery without another launch. A nonformal
  probe also launches once, outside frozen P0, and cannot create database, P0, checkpoint, RAW,
  snapshot, or report effects; its temporary export is deleted after validation.
- RAW Package Contract v1 remains the canonical downstream boundary. A versioned source-evidence
  V2 sidecar records detected encoding, artifact identity, and capability-profile identity while
  historical V1 packages remain readable.
- The 2026-10-13 personal probe remains nonformal evidence and is not imported, replayed, or used
  to satisfy P0 readiness.

## Alternatives considered

- **Hard-code every CLI version:** rejected because release numbers do not prove or invalidate the
  required behavior and would force code changes for compatible upgrades.
- **Accept any executable and infer behavior opportunistically:** rejected because silent command,
  count, authentication, or encoding changes could publish incomplete or misinterpreted data.
- **Select behavior from a version-to-dialect table:** rejected because it still couples CardBI to
  release labels and treats the label as stronger evidence than the observed contract.
- **Use only manual CSV delivery:** retained as an incident fallback at the RAW boundary, but it
  does not satisfy scheduled managed acquisition or source-attempt evidence.
- **Read a configurable arbitrary command/result mapping:** rejected because configuration could
  inject arguments or redefine completeness without reviewed code and tests.

## Consequences

- A compatible future CLI can be adopted by approving its artifact SHA-256 and reusing an existing
  capability profile.
- A real behavioral change requires a new tested capability implementation even if the CLI keeps
  the same version string.
- Personal login can support isolated functional probing without becoming a production dependency.
- Operations owns encrypted profile provisioning and renewal; CardBI no longer handles plaintext
  SmartBI passwords for CLI profile creation.
- The adapter gains explicit native-result normalization and source-evidence V2 compatibility.
- If the CLI stops exposing authoritative completeness evidence, acquisition becomes unavailable;
  CardBI does not substitute file line count for an upstream total.
- Metrics, pages, APIs, report snapshots, currency rules, and transaction semantics are unchanged.

## Security and privacy

- Capability documents are non-secret, canonical, digest-bound, and contain only closed IDs.
- No arbitrary argv, JSON pointer, path, URL, account key, username, or credential is accepted from
  a capability document.
- Personal-profile mode cannot import publisher, P0, MySQL, warehouse, or report effects.
- Managed profiles are CLI-created, encrypted, service-account-owned, ACL-restricted, and included
  in host attestation. CardBI never falls back to a personal profile.
- Native stdout/stderr, complete commands, profile paths, account keys, source rows, PAN-like data,
  authorization values, and secrets remain excluded from logs and ordinary evidence.
- Unknown result, encoding, file identity, count, or publication outcomes fail closed and preserve
  no-blind-rerun behavior.

## Migration

1. Introduce capability-profile and native-result normalization interfaces with synthetic tests.
2. Add version-independent artifact evidence and remove source-code version allowlists.
3. Replace GB18030-only conversion with exact-schema strict encoding detection.
4. Add SourceEvidenceV2 while retaining V1 verification/replay.
5. Replace legacy config materialization with explicit personal-probe and managed encrypted-profile
   bindings.
6. Update managed attestation/readiness, operations documentation, and P0 approval bindings.
7. Switch future managed executions only after the revised full acceptance matrix passes.

Existing RAW packages, ODS inputs, warehouse snapshots, and published reports are not rewritten.
Any formal P0 effect prevents silent rebinding; changes then require the existing stop and explicit
continuation process.

## Rollback

Rollback restores a previously approved executable, capability profile, and encrypted profile as a
single deployment identity. It retains all RAW packages and ledgers, does not move checkpoints or
publication pointers backward, and does not repeat unknown source effects. If no compatible
deployment is available, acquisition stops while the previous published snapshot remains readable.

Rollback must not restore hard-coded version gates, plaintext profile construction, personal
production acquisition, implicit preview limits, or best-effort encoding guesses.

## Impacted contracts

- ADR-0001 managed extraction and RAW boundary
- Round 2 `SmartBiCliExtractor`, command, result, credentials/profile, encoding, package, events,
  settings, and operations contracts
- RAW Package Contract v1 source-evidence sidecar
- Round 3 attestation, readiness, execution intent, and one-source-attempt controls
- repository secret/redaction scans and managed Windows host baseline

## Acceptance evidence required

- arbitrary future version strings pass when capability behavior is unchanged;
- incompatible behavior fails regardless of version string;
- exact artifact and capability-profile digests are attested;
- UTF-8 and GB18030 source fixtures canonicalize with exact-schema detection;
- V1 and V2 source evidence verify without historical rewrites;
- personal probe cannot reach formal/P0/database/publication effects;
- managed mode cannot use a personal or plaintext profile;
- complete count reconciliation and no-blind-rerun recovery pass synthetic and MySQL integration
  tests;
- formatter, linter, strict type checker, full tests, migrations, security scans, and diff checks
  pass on the final reviewed tree;
- no additional real SmartBI request is part of implementing this ADR.

Documentation slice status (2026-10-16): the decision is accepted, but this update is not final
software acceptance or completion of Task9. Tasks7/8 and Task9 synthetic integration must be
verified together later. Managed-node, service-identity, encrypted service-profile, and renewed
readiness/approval prerequisites remain unfulfilled. The historical personal probe and synthetic
compatibility fixtures cannot satisfy formal managed-source validation. No exploratory source query
is permitted by this documentation update. MySQL remains independent 8.4 / InnoDB / `utf8mb4`, with
a validated injected DSN; the sample's eight chapters and shared snapshot/report semantics remain
unchanged.

## Related design

- [SmartBI CLI Capability Contract Design](../superpowers/specs/2026-10-13-smartbi-cli-capability-contract-design.md)
