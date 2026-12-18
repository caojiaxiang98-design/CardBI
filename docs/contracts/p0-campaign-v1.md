# P0 Campaign Contract v1

P0 Campaign Contract v1 freezes the source-request scope for the Round 3
capability validation. It is a definition and verification contract only:
building, serializing, reading, or verifying the manifest performs no source,
filesystem, database, network, credential, or process operation.

## Frozen scope

The contract contains exactly fourteen units: two institutions for each China-time
business date from `2026-08-01` through `2026-08-07`, inclusive.

| Field | Contract value |
| --- | --- |
| Contract version | `1` |
| Campaign ID | `round3-p0-capability-validation-v1` |
| Source alias | `card_order2.v1` |
| Source resource | `Iff80808101836a1f6a1fe2e5018383a6702c4dc0`, resolved through the Round 2 closed source registry |
| Institution registry | `100570000001` → `AUB`; `101590000109` → `SwiftPass(HongKong)` |
| Business-date timezone | `Asia/Shanghai` |
| Source timestamp semantics | `timezone_unconfirmed` |
| Source limit | absent, represented by JSON `null`; a formal query must not add `--limit` |

Units are ordered first by `business_date`, then by `institution_id`, both
ascending. Ordinals are the exact integers `1` through `14` in that order. Each
unit carries a neutral Round 2 `BatchIdentity` and the exact Round 2 source
parameter mapping:

```json
{
  "source_alias": "card_order2.v1",
  "institution_id": "<the unit institution ID>",
  "start_date": "<the unit business date>",
  "end_date": "<the same unit business date>"
}
```

`start_date`, `end_date`, and `BatchIdentity.business_date` must be equal. A
multi-day unit, duplicate identity, missing identity, additional identity,
different order, alternate alias/resource, changed institution mapping, or
non-null limit is not Contract v1.

## Unit identity and metadata

The stable identity of one unit is:

```text
source_resource_id × institution_id × business_date
```

The ordinal is canonical campaign order, not an independent source identity.
`created_at_utc` and `created_by` describe creation of the manifest. They are
covered by the manifest digest but do not enter any unit identity. The checked-in
builder uses `2026-10-08T00:00:00Z` and `cardbi.round3.p0.contract` so repeated
builds produce the same bytes and digest.

## Runtime types and immutability

`P0Institution`, `P0Unit`, and `P0CampaignManifest` are frozen, slotted
dataclasses. Canonical values use exact runtime types, not coercion:

- strings are exact `str` instances;
- ordinals and `contract_version` are exact `int` instances, so booleans and
  integer subclasses are rejected;
- business dates are exact `date` instances;
- creation time is an exact, whole-second, UTC-aware `datetime`;
- collections are exact tuples containing exact contract-class instances;
- `batch_identity` is an exact Round 2 `BatchIdentity` whose fields are also
  revalidated with exact canonical types;
- `limit` is exactly `None`; and
- `manifest_sha256` is exactly 64 lowercase hexadecimal characters.

The source-parameter view is read-only. `verify_integrity()` revalidates types,
scope, and digest, including after an object-bypass mutation. JSON reading
rejects duplicate keys, extension keys, missing keys, reordered fields,
non-canonical encodings, and digest mismatches.

## Canonical serialization and digest

Canonical JSON is UTF-8 without BOM or trailing newline. It uses no insignificant
whitespace, emits non-ASCII text directly, and preserves the declared field order.
The top-level fields are:

```text
contract_version
campaign_id
timezone
source_timestamp_semantics
institutions
units
created_at_utc
created_by
manifest_sha256
```

Institution fields are `institution_id`, then `name`. Unit fields are `ordinal`,
`batch_identity`, `source_parameters`, then `limit`. Batch fields are
`source_resource_id`, `institution_id`, then `business_date`. Source-parameter
fields are `source_alias`, `institution_id`, `start_date`, then `end_date`.

`manifest_sha256` is the lowercase SHA-256 of the canonical top-level object
through `created_by`; the `manifest_sha256` field itself is excluded. The frozen
builder digest is:

```text
9b65957f51099ade5eb755a9712622598ffb5156affcf63f368183f1efe10e3d
```

`P0_MANIFEST_V1` is the canonical immutable instance.
`build_round3_manifest()` returns a fresh equal instance, and
`P0CampaignManifest.from_json_bytes()` accepts only the complete canonical wire
representation.

## Source-attempt meaning and no-rerun rule

This manifest authorizes no request by itself. Later readiness and coordinator
contracts must establish a zero-effect readiness decision before they can create
an execution intent. Once durable evidence says a unit's formal source request
was attempted or may have executed—including a Round 2 source attempt, contained
child launch, `launched` effect, or `unknown` effect—the unit's one formal launch
allowance is permanently consumed.

A mismatch, zero-row result, source failure, timeout, schema drift, partial
result, unknown effect, package failure, or input failure is analyzed from
preserved evidence. It never authorizes a second SmartBI request for the unit.
RAW replay and database-only recovery may repeat because they do not invoke the
source.

The Round 2 start gate checks P0's allowance inside the source-unit lock and
transaction, using a current locking read of durable attempts. Inside that same
transaction it revalidates the current authorization shared with intent issuance:
all earlier authoritative chains, the latest halt and its chronology, the exact
continuation and approval token, and the latest approval (even when a newer
approval has the same readiness digest). Locks remain source identities → P0
units → campaign; source identities are locked exclusively from the outset so
concurrent starts never upgrade shared scope locks. A cached intent is never
sufficient authority. Immutable scope
discovery is rechecked by a locking read; a snapshot missing a newly registered
P0 binding fails closed instead of permitting an ordinary Round 2 attempt.
Registration
binds the unit to P0 but does not authorize source work: the start gate requires
exactly one committed execution intent matching the source run. A P0-bound
attempt requires `kind = source`, `source_attempt = 1` and `retry_ordinal = 1`; changing the
durable ID under the same intent token cannot create another attempt, including
after failure with no RAW package. An exact retry of the same durable attempt
may inspect/recover its database commit only when its source run, sequence,
kind, fence, and running state match. The exact final reread after `INSERT IGNORE`
is a current locking read, so a concurrent winner remains visible to an older
REPEATABLE READ transaction. Ordinary non-P0 Round 2 source retries
retain their existing policy.

## Stop states and evidence references

Later campaign components may report these evidence-derived states:

- `not_attempted`: no child, Round 2 attempt, launch, or possible-source-effect
  evidence exists;
- `source_attempted`: the formal allowance is consumed but complete RAW is not
  yet established;
- `raw_complete`: immutable RAW evidence is complete but the input is not yet
  committed;
- `input_committed`: matching immutable input-version lineage is committed;
- `failed`: a resolved contract or processing failure is preserved; or
- `unresolved`: source effect, package publication, or commit outcome remains
  uncertain.

Any attempted unit that is not `input_committed` stops automatic campaign
dispatch. Continuation can address only later, genuinely unattempted units under
the separately audited Round 3 continuation contract. It never restores launch
eligibility for an attempted unit.

The authoritative attempt `safe_error_code` is checked for every earlier chain,
both when recording continuation and when issuing/using the next intent. An
operator's `classified_cause` cannot override these campaign-wide source codes:

| Plan category | Authoritative codes |
| --- | --- |
| Authentication/permission | `SMARTBI_AUTHENTICATION_FAILED`, `SMARTBI_PERMISSION_DENIED` |
| CLI identity/expiry | `SMARTBI_TOOL_EXPIRED`, `SMARTBI_CREDENTIAL_EXPIRED`, `SMARTBI_ARTIFACT_INVALID`, `SMARTBI_TOOL_NOT_FOUND`, `SMARTBI_TOOL_UNSUPPORTED`, `SMARTBI_TOOL_HEALTH_INVALID`, `SMARTBI_CREDENTIAL_HEALTH_INVALID`, `SMARTBI_HEALTH_EVIDENCE_MISMATCH` |
| Parameter/scope mismatch | `SMARTBI_BATCH_MISMATCH`, `INSTITUTION_MISMATCH`, `BUSINESS_DATE_MISMATCH` |
| Schema drift | `SMARTBI_SCHEMA_ERROR`, `SCHEMA_MISMATCH`, `SCHEMA_DRIFT` |
| Prohibited fields | `PROHIBITED_CARD_DATA` |

Unresolved/resolved source-effect history is independently rejected by the
authoritative chain gate. Manifest and database-grant failures fail their own
digest/permission checks. No new failure semantics are inferred from an unmapped
code. Resolved unit-local timeout/count failures (including `SMARTBI_TIMEOUT` and
`SMARTBI_ROW_COUNT_MISMATCH`) retain the existing audited continuation conditions;
NULL alone does not prove a safe chain, and a permitted continuation never reruns
the affected unit.

Authoritative evidence remains in the existing Round 2 source unit, attempt,
launch/effect, and immutable RAW-package records, plus the existing immutable
input-version lineage. Later P0 persistence stores references to that evidence;
it must not copy or weaken Round 2 facts. This contract contains no credentials,
commands, paths, source rows, database identifiers, or mutable operational state.
