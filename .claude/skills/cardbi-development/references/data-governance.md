# CardBI Data Governance

## Layer contract

| Layer | Responsibility | Forbidden behavior |
|---|---|---|
| RAW | Preserve CLI JSON, query parameters, file metadata/hash, original CSV or approved immutable archive, code/CLI version | Cleaning, deduplicating, or overwriting evidence |
| ODS | Parse types, validate, deduplicate within source, retain versions/conflicts, atomically commit immutable input versions | Direct unvalidated overwrite; using raw rows as facts; equating ingestion commit with report publication |
| DWD | Canonical transaction/return/chargeback/fraud facts and conformed dimensions built from fixed input versions | Reading mutable current rows during a snapshot build; combining overlapping views without verified linkage |
| DWS | Reusable aggregates at documented grain from the same fixed inputs | Page-specific contradictory formulas |
| ADS | Validated snapshot-specific report/API/conclusion models | Exposing incomplete builds or recomputing core semantics in templates |

Every row from ODS onward carries source ID, institution, batch/run ID, observed/committed timestamps, input-version identity, and lineage to RAW evidence. Derived outputs also bind to the report snapshot and its publication state.

## Batch unit and ledger

Use `source_resource_id × institution_id × business_date` as the extraction/retry unit. Record:

- `run_id`, source/view ID, institution, date range, parameters;
- CLI/app version, start/end, attempts, status and error stage;
- returned path without exposing it to clients, file size/hash, raw rows;
- parsed, quarantined, deduplicated, conflict, inserted and updated counts;
- validation result, committed `input_version`, ODS commit status, extraction checkpoint, and report-build/publication linkage.

Batch ledger states distinguish pending, running, extracted, validated, ODS committed, and failed. Report build/publication states are separate: pending, building, validated, published, and failed. Only a confirmed ODS/input-version commit advances the extraction checkpoint; only a confirmed snapshot-pointer switch advances report publication. Use stable batch/version identities and record retry attempts separately so a rerun does not create duplicate commits or publications.

## MySQL two-stage publication

1. Archive unchanged RAW CSV/CLI JSON and parameters with hash, size, row count, code/CLI version, and `run_id`. Load a run-scoped staging area; do not write the ODS current table directly.
2. Validate schema, types, date/institution coverage, currencies, amounts, candidate keys, duplicates, conflicts, and enum drift. Deduplicate equal rows, retain conflict/version evidence, and quarantine empty keys before selecting eligible facts. A quarantined row is never a normal transaction fact; the quality contract determines whether remaining coverage is publishable.
3. Commit ODS changes, immutable versions/conflicts, batch statistics/ledger, and an immutable `input_version` in one explicit short MySQL DML transaction. An input version identifies a reproducible set of immutable row versions and source batches; an ID pointing only to mutable ODS current rows is insufficient. This stage commits ingestion and may advance the extraction watermark; it does not publish a report snapshot.
4. Build DWD, DWS, and ADS using a fixed, recorded input-version manifest. Bind candidate `snapshot_id`, source batch evidence, metric/mapping versions, coverage, and cutoff to the build. Validate all derived layers and reconciliations before making the snapshot readable as published. Never resolve inputs from the latest ODS state midway through the build.
5. Freeze the complete report snapshot. In a separate short DML transaction, atomically switch its report publication pointer and record publication status/audit. Serialize competing publishers and check the expected prior pointer/version so an older build cannot overwrite a newer publication. API, Dashboard, HTML, PDF, and CSV pin the same published `snapshot_id`; explicit historical reads pin the requested previously published snapshot.
6. Any extraction, staging, ODS commit, build, validation, or pointer-switch failure leaves the previous published report snapshot available. Preserve a successfully committed input for recovery when a later build fails; report failure does not undo confirmed ingestion. Interrupted first publication exposes an unavailable state, never a partial snapshot.

Published snapshots and their input manifests are immutable. Late observations, corrected mappings, or changed metrics create new versions/snapshots; retain the source and versioned dependencies needed to reproduce historical results under the retention policy.

DDL/migrations never enter either DML publication transaction. `REPLACE INTO` is forbidden, and generic `ON DUPLICATE KEY UPDATE` is not fact conflict handling. For transaction boundaries, whole-transaction rollback after lock errors, bounded retries, and unknown-commit recovery, follow [architecture-and-code-standards.md](architecture-and-code-standards.md). Unknown commit recovery must query the ledger, input version, snapshot, and pointer before retrying any stage.

## Deduplication

Current validated candidate key for `刷卡交易订单2`:

```text
source_resource_id + institution_id + system_trace_no
```

It is a source-local candidate, not an assumed global key. Revalidate uniqueness, empty keys, state changes, and late updates for new dates, institutions, repeated extractions, and views.

- Same key + same content: one current ODS row; all RAW occurrences remain auditable.
- Same key + different content: retain versions/conflict evidence and select current state by an explicit source-update/valid-observation rule. If source update time is absent, an older batch must never silently overwrite newer observations; unresolved ordering remains a visible conflict.
- Missing key: quarantine, retaining a batch-scoped technical identity for traceability; never collapse all null keys together or promote them to accepted facts merely by assigning an ID.
- `row_hash` detects content equality; it is not the universal business key.

Different business views may contain the same transaction. `刷卡交易订单2` is the first-release primary fact source; `刷卡交易订单` may supply validated non-overlapping coverage/history or enrichment after a verified join. Otherwise report views separately; never add overlapping source totals.

Known 2026-08-01 evidence: SwiftPass 14,052 raw → 8,921 deduplicated; AUB 37,069 raw → 23,220 deduplicated. These are regression fixtures, not permanent volume expectations.

## Core types and unknowns

- Read every identifier as string and store business IDs as MySQL `VARCHAR`; preserve leading zeros and long numeric text.
- Normalize formatted IDs such as `"1,017.00"` through explicit mapping while retaining the source value.
- Use explicit `DECIMAL(p,s)`/`NUMERIC(p,s)` for money with currency-specific rounding, range, and scale constraints; retain original text and reject/quarantine invalid precision before loading. `NUMERIC` is MySQL's `DECIMAL` synonym, not an invalid type.
- Store source-time text, parsed UTC timestamps, and timezone confirmation status separately; no guessed source timezone. Store only non-core extension metadata in `JSON`, with core/filter/join fields in ordinary columns.
- Unknown, null, unmapped, unavailable, and zero are distinct values.
- New enum/code values enter an observable unknown bucket and maintenance queue; never drop them silently.

## Transaction metrics

Default population is consumption only. Returns/refunds and authorization flows are separate facts.

```text
terminal_consumption = successful_consumption + failed_consumption
terminal_success_rate = successful_consumption / terminal_consumption
```

Current primary view omits pending, reversed, and chargeback lifecycle states. If later added, define a new attempt/lifecycle metric instead of rewriting historical terminal success rate.

Attempt amount, successful amount, refund amount, settlement amount, fee, and revenue are separate concepts. Failed attempt amount is not lost revenue; successful amount is not net revenue.

## Currency and buckets

- Aggregate money by source currency by default.
- Do not use 1:1 or inferred FX.
- Unified currency requires an approved dated rate with base/quote, source, version, precision, and missing-rate behavior.
- Retain original amount and currency alongside converted amount.
- Compute amount buckets per currency using a versioned definition; do not compare the same nominal bucket across USD/HKD/PHP as equivalent value.

## Cards, BIN, issuer, and wallet

- Current masked PAN (`BIN6 + ****** + last4`) is `masked_card_group`, not a guaranteed card/customer identity.
- Precise card frequency, cross-MID tracking, and unique-card counts require an irreversible stable cross-channel token.
- BIN6 ranking may be displayed as BIN6 only. Issuer, country, network, product, and MADA require a versioned approved BIN6/BIN8 mapping with match/unknown rates.
- Payment type labels currently do not prove Apple Pay or Google Pay. `mobile` in a name is not a wallet mapping.

## 3DS and failures

- `on 3DS`/`non 3DS` is a source tag, not authentication success, challenge outcome, abandonment, exemption, or liability shift.
- Display raw response codes and completeness first.
- Unified failure categories require an institution/channel/card-brand/version-specific maintained dictionary.
- Never ask a model to guess an unmapped code. Keep `unknown/unmapped` visible.
- Statistical category contribution is not causal proof.

## Chargeback and fraud

- A chargeback is not automatically fraud.
- Distinguish event-period reporting from original-transaction cohort reporting.
- Without a verified case key and original transaction key, offer only validated independent event aggregates; do not calculate cohort chargeback rate.
- Fraud analysis records label source, label time, version, and observation cutoff.
- Linkage through masked card, merchant, amount, and date is not a substitute for an order key.

## Data quality gates

Before ODS commit and again for the fixed-input report build as applicable, verify:

- expected schema and types;
- CLI row count vs parsed count;
- key nulls, duplicates, content conflicts and enum drift;
- requested vs observed date/institution coverage;
- currency and precision validity;
- reconciliation identities such as terminal consumption = success + failure;
- variance against prior comparable batches with explainable thresholds;
- staging-to-ODS-input and ODS-input-to-DWD/DWS/ADS row/count/amount reconciliation;
- frozen input manifest, source batch evidence, metric/mapping versions, snapshot completeness, and expected publication pointer.

A failed gate preserves the previous published snapshot and produces an actionable batch error.
