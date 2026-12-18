# RAW Package Contract v1

RAW Package Contract v1 is the immutable wire format for transferring one
offline source extraction into CardBI. A package is evidence, not a mutable
working directory. Producers must not include credentials, full PAN, CVV,
session material, or real sensitive data in examples and tests.

## Directory layout

Each package directory contains exactly the contract artifacts below:

```text
<package-root>/
├── manifest.json
├── data.csv
├── cli-result.json
├── data.csv.sha256
└── COMPLETE
```

The managed SmartBI producer adds the following backward-compatible producer
evidence. Contract v1 consumers continue to require and consume only the five
files above; they ignore these extensions unless they explicitly implement the
source-evidence contract.

```text
<package-root>/
├── source-export.csv
├── source-export.csv.sha256
├── source-evidence.json
├── producer-result.json
└── producer-result.json.sha256
```

`manifest.json`, `cli-result.json`, and `data.csv` use UTF-8 encoding.
`data.csv` follows RFC 4180 quoting rules and uses the header names, order,
and count declared by `columns`. `data.csv.sha256` records the data file's
SHA-256 digest as exactly 64 lowercase hexadecimal characters.

For managed `card_order2.v1`, `cli-result.json` retains the complete parsed safe v1 result
envelope: exact batch identity, nonnegative `rowCount`/`totalRows`, bounded reported tool version,
and strict UTC tool/credential expiry timestamps. `producer-result.json` is the immutable
`cardbi.smartbi-producer-result.v1` envelope containing the allowlisted one-day query controls
plus the managed tool version and both canonical UTC expiry controls,
that complete result envelope, and `actualSourceAttemptCount` (1–6). Its SHA-256 sidecar uses
the same lowercase digest, two spaces, filename, LF format as the data sidecar. Verification
requires the query source/institution/date to match the manifest, start=end=business date,
the nested result to pass the same strict validator as the live CLI result, its batch/status/counts
to match the manifest, its tool version and both expiry timestamps to exactly match the query,
`cli-result.json` to equal that embedded result, and the producer digest to match. Omission,
malformation, or mismatch fails closed, including recovery. The ingestion core accepts a complete batch only
when CLI counts equal the manifest and parsed CSV row counts.

`source-export.csv` preserves the retained source bytes exactly and is not a
consumer input. `source-export.csv.sha256` contains exactly 64 lowercase
hexadecimal characters, two spaces, `source-export.csv`, and a final LF. Its
hash is independent from the canonical `data.csv` hash. The source file keeps
its original encoding, BOM and CSV line endings.

`source-evidence.json` is strict UTF-8 JSON with no unknown or duplicate fields.
Historical SourceEvidenceV1 has exactly these fields:

| Field | Type and rule |
|---|---|
| `schema_version` | Integer literal `1` |
| `file` | Literal `source-export.csv` |
| `digest_file` | Literal `source-export.csv.sha256` |
| `encoding` | Literal `gb18030` |
| `file_size` | Non-negative integer byte count |
| `sha256` | Exactly 64 lowercase hexadecimal characters |
| `retention` | Literal `raw-package`; retained and expired with the immutable package under the approved RAW retention policy |

New `RawPackagePublisher` publication always emits frozen SourceEvidenceV2.
It consumes a `NormalizedExtractionResult`, detected `CanonicalCsvEvidence`,
matching `SmartBiArtifactEvidence`, and the approved `SmartBiCliCapabilityProfile`.
V2 retains the fixed filenames, strict nonnegative byte size, source SHA-256 and
`raw-package` retention fields above, with these exact replacements/additions:

| Field | Type and rule |
|---|---|
| `schema_version` | Exact integer literal `2`; booleans, floats and strings are rejected |
| `encoding` | Detected `utf-8`, `utf-8-sig`, or `gb18030` |
| `encoding_contract` | Literal `exact-card-order2-header-detect-v1` |
| `executable_sha256` | Exactly 64 lowercase hexadecimal characters |
| `reported_version` | Nonempty trimmed opaque UTF-8 text, at most 256 bytes, no controls or line separators; never a behavior selector |
| `capability_profile_id` | Literal `smartbi-native-query-v1` |
| `capability_profile_sha256` | SHA-256 of the canonical approved closed capability profile |

`SourceEvidence` is the V1/V2 union. Verification dispatches only on the exact
integer `schema_version`, rejects unknown versions/fields/types, and never infers
a version from field presence. If any source artifact exists all three must
exist; managed SmartBI packages always require them. Verification holds regular
non-reparse file handles for all three through the final stability checks,
validates the original byte count, SHA and exact digest sidecar, and for V2
independently detects encoding using the named contract. It reconverts the held
source into a streaming hash/count sink and requires identical canonical size,
digest, columns and row count. Detection uses original bytes, never a CLI claim.

V2 `producer-result.json` uses `cardbi.smartbi-producer-result.v2`: the same safe
query/result/count fields as V1 plus `sourceEvidence`, exactly equal to the V2
sidecar. Its digest covers that binding. The reported version must also equal
the manifest and audit result. `cli-result.json` remains a safe normalized v1
audit projection; native stdout and output paths are not serialized. This
projection does not change the evidence schema to V1. A V2 producer cannot
request V1 or fall back to it; relabelling its sidecar as V1 fails producer
verification. Recovery requires the exact original evidence and package bytes.

Temporary Task6/Task7 compatibility: old service/operations call sites and their
integration harnesses explicitly use `HistoricalRawPackagePublisher`. It accepts
only the historical `SmartBiCliResult` and GB18030 evidence, rejecting normalized
results even if their bytes happen to be GB18030. It is separate from the new V2
producer and is not a native production fallback. Task7 must migrate those call
sites before enabling native managed acquisition.

Historical V1 packages (including canonical packages predating source sidecars)
remain replayable without modification. V1 source evidence is checked under its
original schema; V2 detection is not retroactively imposed. No verifier repairs,
rewrites, or upgrades retained evidence. Both source versions expire together
with the immutable package under the approved RAW retention policy; expiry does
not authorize rewriting or dropping evidence from a retained package.

The sidecar contains no command, credential, source row, or physical source
path. Canonical RAW Contract v1, its five downstream files, package path,
COMPLETE-last publication and ingestion inputs are unchanged. There is no ODS,
DWD/DWS/ADS, metric, API or report schema migration.

## Manifest

`manifest.json` is a UTF-8 JSON object. Unknown fields are rejected. All
fields are required, including nullable `safe_error_code`.

| Field | Type and rule |
|---|---|
| `contract_version` | Integer literal `1` |
| `run_id` | Non-empty string |
| `source_resource_id` | Non-empty stable source-resource string |
| `source_name` | Non-empty safe source display name |
| `institution_id` | Non-empty string; leading zeroes are significant |
| `business_date` | ISO 8601 calendar date |
| `extractor_type` | Non-empty string |
| `extractor_version` | Non-empty string |
| `source_tool_version` | Non-empty string |
| `started_at` | UTC-aware ISO 8601 timestamp |
| `finished_at` | UTC-aware ISO 8601 timestamp, not before `started_at` |
| `raw_row_count` | Non-negative integer; source rows, not transaction volume |
| `data_file` | Non-empty string; v1 uses `data.csv` |
| `data_file_size` | Non-negative integer byte count |
| `data_file_sha256` | Exactly 64 lowercase hexadecimal characters |
| `columns` | Non-empty ordered list of unique, non-empty strings |
| `status` | `success` or `zero_rows` |
| `safe_error_code` | String or null; never secret or sensitive detail |
| `attempt` | Positive integer |
| `source_node_id` | Non-empty safe producer-node identifier |
| `classification` | Non-empty data classification string |

The accepted status values are:

- `success`: extraction completed and produced one or more data rows.
- `zero_rows`: extraction completed successfully with no data rows.

## Publication and correction

The producer builds under
`<staging>/<source-alias>/<institution>/<date>/<run_id>.partial` on the same
filesystem volume as the RAW root. It writes, flushes, fsyncs, and closes every
canonical and producer-evidence file, then verifies the candidate while
`COMPLETE` is absent. The producer creates, flushes, and fsyncs `COMPLETE` last,
fsyncs the candidate directory where supported, and atomically publishes with
no replacement to
`<raw>/<source-alias>/<institution>/<date>/<run_id>`.

A consumer must treat a package without it as incomplete and must verify size,
digest, schema, and paths before acceptance.

An existing destination makes the publication call return `PACKAGE_CONFLICT`;
publication never conflates collision handling with recovery. A separate
recovery operation succeeds only when one no-follow package-directory identity
is held while every expected file is opened relative to it and the manifest,
marker, size, digest, and bytes verify exactly. Any mismatch is
`PACKAGE_CONFLICT`; the producer never overwrites or merges it.
Failures before visibility preserve the private `.partial` directory as a
non-final orphan and return its opaque retained object identity for bounded
Task 7 recovery. Pre-verification failures have no `COMPLETE` marker and cannot
be accepted as RAW packages. This task never renames, unlinks, or recursively
deletes a named candidate or retained-copy staging object during failure
handling. After
visibility, an uncertain directory sync, identity check, or process outcome is
`PUBLICATION_INDETERMINATE`: the visible object is preserved and recovery
reopens and verifies it. Publication never performs name-based rollback or a
blind retry after the atomic commit point.

The producer holds each managed root and path component with no-follow identity
checks while it is used and rechecks the actual candidate and final-parent
volumes immediately before the atomic move. A replaced or uncertain
candidate/temp name is left exactly where it is; failure handling performs zero
destructive or relocating pathname operations. Later bounded reclamation is a
ledger/recovery responsibility and may act only on the recorded object identity.

After `COMPLETE` exists, every package artifact is immutable. A correction
creates a new package with a new `run_id` and attempt; it never overwrites,
renames, or edits the completed package.

## Round 1B persistence boundary

The MySQL ingestion boundary consumes only a package that has passed this contract and the
versioned `card_order2.v1` parser/classifier. A successful commit records the RAW SHA-256,
schema/parser/dedup versions, immutable accepted row versions, exact input membership and the
source/institution checkpoint. Replaying the same deterministic input does not reread or modify
the RAW package. Rejected conflict or quarantine batches retain safe row numbers and digests but
create no normal input version and do not advance the checkpoint.

Database recovery never substitutes for RAW verification. If durable commit evidence is partial
or contradictory, processing fails closed; operators diagnose from the ledger and immutable RAW
package without requesting SmartBI again.

## Complete synthetic example

```json
{
  "contract_version": 1,
  "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
  "source_resource_id": "resource-card-order-2",
  "source_name": "synthetic-card-order-2",
  "institution_id": "101590000109",
  "business_date": "2026-08-01",
  "extractor_type": "synthetic-test",
  "extractor_version": "1.0.0",
  "source_tool_version": "test-only",
  "started_at": "2026-08-01T01:00:00Z",
  "finished_at": "2026-08-01T01:01:00Z",
  "raw_row_count": 2,
  "data_file": "data.csv",
  "data_file_size": 256,
  "data_file_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "columns": ["交易时间", "系统流水号", "机构编号"],
  "status": "success",
  "safe_error_code": null,
  "attempt": 1,
  "source_node_id": "test-node",
  "classification": "sensitive"
}
```
