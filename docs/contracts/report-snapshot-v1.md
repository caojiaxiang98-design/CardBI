# Trusted Report Snapshot Contract v1 (S0)

Status: implementation frozen for the unified verification cycle; runtime acceptance is **DEFERRED**.
This contract fixes value types and ports only. It supplies no source request, production qualification,
metric formula, amount bucket, behavioral rule, quality tolerance, timezone approval or publication.
The nine-file write set contains six pure modules, this document, contract tests and synthetic helpers.

## Value and serialization rules

Every DTO is a `frozen=True, slots=True` dataclass. Collections are tuples; nested mutable containers,
mutable dataclasses and floats are rejected, rather than copied or coerced. No embedded dictionaries,
lists, sets, arbitrary metadata or `**kwargs` are part of the contract. Transient dictionaries/lists
used to encode JSON are not retained inside DTOs. All constructor parameters are explicit; no DTO
has default approval, cutoff, scope or limits.

IDs are case-sensitive strings. Preserve leading zeros and Unicode without case folding or Unicode
normalization. Existing ODS limits apply: source ID 255 characters; institution, payment channel,
owning channel and payment type IDs 128; merchant ID 255; run ID 64. Digests (including input-version,
row-version and snapshot IDs) are exactly 64 lowercase hexadecimal characters, mapped to `BINARY(32)`
at a future DB boundary. Report, campaign and qualification references are at most 64 characters;
metric/module/conclusion identifiers 128; dependency and metric versions 64. Other dimension labels
are at most 128. Invalid fields raise only `SnapshotContractError` with a closed safe code.

Dates are exact `date`, not `datetime`; windows are closed and must satisfy start ≤ end. Timestamps
are aware with UTC offset zero, encoded as ISO UTC with six fractional places and `Z`. Naive or
non-UTC timestamps are refused. The requested business date uses China's natural day; that control
does not confirm the source event timezone. `source_hour` is an integer 0–23 from source text, not
an inferred UTC event hour. `confirmed_event_utc` is optional and must remain `None` until the builder
has an approved timezone receipt. Source text and default parsed UTC remain internal ODS fields.

Money is finite `Decimal` compatible with existing `DECIMAL(65,2)` (63 integral digits). Reject float,
nonfinite values, nonzero excess fractional places and overflow; do not round implicitly. Fixed money
strings always have two decimal places (`"0.00"`, including signed zero). Encoding and validation do
not use ambient Decimal arithmetic precision. Ratios remain finite Decimal at their calculation
precision, use fixed notation and remove insignificant trailing zeros; no quantization to two places.
Counts are non-bool integers in the existing unsigned BIGINT range. Currency is uppercase three-letter
source currency; amounts are never summed across currencies by this contract. Negative Decimal
amounts are not reclassified by DTO validation; eligibility is a versioned metric/source responsibility.

Missing dimension text is represented by the explicit string `unknown`; never an empty dimension,
merchant-name identity, or guessed mapping. Unknown source enum text may be preserved as text.
Filter tuple `()` means unrestricted for that dimension, while the institution tuple must be nonempty.
Institution/filter allowlists are sorted and deduplicated; case differences remain distinct.
`CapabilityState` is defined only in `report_input`: `available`, `degraded`, `unavailable`.
Unavailable values are `None`, with a reason; genuine zero is a numeric zero backed by complete
validated coverage. `0/0` is unavailable, not zero percent. Degraded results require reason codes.

## Input fields and canonical manifest

`report_input.py` fixes these fields in the listed order:

| DTO | Complete fields |
|---|---|
| `DateWindow` | `start: date`, `end: date` |
| `InputSelection` | `batch_identity: BatchIdentity`, `input_version_id: str`, `run_id: str`, `raw_sha256: str`, `accepted_content_sha256: str` |
| `DependencyVersion` | `kind: str`, `version: str`, `sha256: str` |
| `ReportInputManifest` | `contract_version: str`, `mode: BuildMode`, `inputs: tuple[InputSelection,...]`, `dependencies: tuple[DependencyVersion,...]`, `cutoff_utc: datetime`, `source_time_state: SourceTimeState`, `confirmed_source_timezone: str \| None`, `qualification_id: str \| None`, `manifest_sha256: str` |

`BatchIdentity` retains exactly source_resource_id, institution_id, business_date.
`BuildMode` = `synthetic` / `qualified`; `SourceTimeState` = `timezone_unconfirmed` / `confirmed`.
Contract version is exactly `cardbi.report-input.v1`. Inputs are nonempty, sorted by the complete
batch identity, and unique by both batch unit and input ID. Never select two input versions for one
source × institution × date. Dependencies sort by `kind`, with exactly one version/digest per kind;
even identical duplicate dependencies are rejected. Use `metric:<metric_id>` and `mapping:<mapping_id>`
for those dependency families; other explicitly versioned input processing dependencies may be included.

`canonical_manifest(manifest) -> bytes` encodes all manifest fields except `manifest_sha256`, adds
`"domain":"cardbi.report-input.v1"`, and uses UTF-8 JSON with `ensure_ascii=False`, sorted object keys,
compact separators `(',', ':')`, and no NaN. Inputs/dependencies use the normalized order above.
Batch dates are ISO `YYYY-MM-DD`; cutoff uses the fixed UTC encoding; enum values are strings;
optional fields are explicit JSON null. No BOM or trailing newline is included.

`manifest_sha256 = SHA256(canonical_manifest(manifest)).hexdigest()`.
The constructor validates hash shape; `verify_manifest(manifest) -> None` also validates actual content
binding. To construct a manifest, use a syntactically valid temporary digest, compute canonical bytes,
then `dataclasses.replace` with the actual digest. A provisional manifest is never a valid reader/build
input; all consuming boundaries must call `verify_manifest`.

Synthetic mode has no qualification ID and cannot assert confirmed source time. Qualified mode needs
a qualification reference. Unconfirmed time requires `confirmed_source_timezone=None`. Confirmed time
requires an explicit valid IANA timezone and, for manifests/capability evidence, a qualification ID;
this only validates receipt structure, never grants approval. A qualified constructor is not sufficient
to open production building or publication.

## Fixed input, fact and lineage fields

`report_facts.py` fixes:

| DTO | Complete fields |
|---|---|
| `InputEvidence` | `selection: InputSelection`, `committed_at_utc: datetime`, `raw_count: int`, `parsed_count: int`, `accepted_count: int`, `duplicate_count: int`, `conflict_count: int`, `quarantined_count: int`, `member_sha256: str`, `complete: bool` |
| `FixedInputRow` | `record: PersistedCardOrderVersion`, `selection: InputSelection`, `batch_id: int`, `observed_at_utc: datetime`, `committed_at_utc: datetime` |
| `FixedInputBundle` | `manifest: ReportInputManifest`, `evidence: tuple[InputEvidence,...]`, `rows: tuple[FixedInputRow,...]` |
| `FactDimensions` | `business_date: date`, `source_hour: int`, `institution_id: str`, `payment_channel_id: str`, `owning_channel_id: str`, `merchant_id: str`, `currency: str`, `transaction_type: str`, `card_type: str`, `bin6: str`, `three_ds_tag: str`, `payment_type_id: str`, `response_code: str` |
| `FactLineage` | `input_version_id: str`, `row_version_id: str`, `batch_id: int`, `run_id: str`, `raw_sha256: str`, `observed_at_utc: datetime`, `committed_at_utc: datetime` |
| `DwdFact` | `record: PersistedCardOrderVersion`, `dimensions: FactDimensions`, `kind: TransactionKind`, `confirmed_event_utc: datetime \| None`, `lineage: tuple[FactLineage,...]` |
| `DwdResult` | `facts: tuple[DwdFact,...]`, `unique_fact_count: int`, `member_count: int`, `facts_sha256: str` |

`TransactionKind` = `consumption` / `return` / `refund` / `preauthorization` / `unknown`.
The existing frozen ODS record and its `TransactionStatus` (`成功` / `失败`) are consumed, not redefined.
Their packages load infrastructure; new contracts reference them only under `TYPE_CHECKING` and validate
the existing frozen values structurally at runtime. Runtime annotation reflection on these two external
types must supply an explicit type namespace; it must not implicitly import DB/ingestion packages.

Evidence partitions parsed rows into accepted + duplicate + conflict + quarantined; complete requires
raw = parsed. This is extraction completeness, not production eligibility. Each manifest selection has
one exact evidence record; row members are unique per `(input_version_id,row_version_id)`, accepted
counts match members, and selected/row committed timestamps cannot exceed cutoff. A successful zero-row
input still has evidence and a member digest. Missing input evidence is never a zero-row input.
The reader verifies the durable member digest and immutable record associations, independently of
changing current pointers, checkpoints or batch status. `member_sha256` is SHA256 of canonical JSON
`{"domain":"cardbi.report-members.v1","input_version_id":ID,"row_version_ids":[sorted IDs]}`.

Lineage is nonempty, observed ≤ committed, batch IDs positive. One DWD fact retains all exact selected
member occurrences. Same candidate key and same immutable row version collapse to one fact with all
lineage; differing versions refuse the build (`CONFLICTING_VERSION`), with no implicit latest rule.
The result counts facts and all lineage members separately. Facts/results are internal `repr=False`.
Names, masked groups, source timestamps and ODS row objects never enter the leadership model.

## Requests and statistics fields

`report_metrics.py` fixes:

| DTO | Complete fields |
|---|---|
| `ReportFilters` | `window: DateWindow`, `institution_ids`, `payment_channel_ids`, `owning_channel_ids`, `merchant_ids`, `currencies`, `transaction_types`, `card_types`, `three_ds_tags`, `payment_type_ids` (all remaining fields `tuple[str,...]`) |
| `ReportRequest` | `report_id: str`, `window: DateWindow`, `comparison_window: DateWindow \| None`, `filters: ReportFilters` |
| `MetricDefinition` | `metric_id: str`, `version: str`, `population: str`, `unit: str`, `dimensions: tuple[str,...]` |
| `MetricValue` | `metric_id: str`, `version: str`, `numerator: int \| Decimal \| None`, `denominator: int \| Decimal \| None`, `value: int \| Decimal \| None`, `currency: str \| None`, `state: CapabilityState`, `reason_codes: tuple[str,...]` |
| `DwsCell` | `dimensions: FactDimensions`, `success_count: int`, `failed_count: int`, `attempt_amount: Decimal`, `success_amount: Decimal` |
| `CardGroupCell` | `masked_card_group: str`, `cell: DwsCell` |
| `DwsResult` | `cells: tuple[DwsCell,...]`, `card_groups: tuple[CardGroupCell,...]`, `totals: tuple[MetricValue,...]`, `dws_sha256: str` |
| `BucketDefinition` | `currency: str`, `version: str`, `edges: tuple[Decimal,...]`, `approval_sha256: str` |

Request/filter windows must match. A comparison window is separate from the current filter window.
Cell grain includes all `FactDimensions`, including transaction type and source hour; it does not
imply a confirmed hourly capability. Counts/amounts are sufficient statistics for the documented
population; consumption, return, refund and preauthorization remain separate. Metric implementations
later compute ratios after aggregating numerator and denominator. No formula is implemented here.
When currency is supplied, every non-null numeric field of the money metric must be Decimal money;
count/rate metrics use `currency=None`. Unavailable value must be None, while optional numerator and
denominator can preserve evidence. Available/degraded values must be numeric; a zero denominator
cannot have an available result.

Cells are unique by full dimensions; card cells by group plus full dimensions; totals by metric/version/
currency. Masked groups are internal only, allow explicit `unknown` or masked digit groups (at most
BIN6 before stars and last4 after); they are observations, never physical-card identities. Empty source
masked groups may remain inside ODS records, not inside CardGroupCell. Bucket edges must be finite
two-place Decimal, nonempty and strictly increasing with a supplied digest of approval. S0 provides
no edges, definitions, interval policy or approval evidence; the later capability/build boundary must
verify the receipt and refuse absent approval.

## Coverage, eight chapters and authorized detail fields

`report_models.py` fixes:

| DTO | Complete fields |
|---|---|
| `CoverageCell` | `batch_identity: BatchIdentity`, `input_version_id: str \| None`, `state: CapabilityState`, `reason_codes: tuple[str,...]` |
| `CoverageResult` | `cells: tuple[CoverageCell,...]`, `current_complete: bool`, `comparison_complete: bool`, `continuous: bool`, `reason_codes: tuple[str,...]` |
| `CapabilityEvidence` | `source_inputs: tuple[InputSelection,...]`, `source_time_state: SourceTimeState`, `confirmed_source_timezone: str \| None`, `mapping_versions: tuple[DependencyVersion,...]`, `event_inputs: tuple[InputSelection,...]`, `bucket_approval_sha256s: tuple[str,...]`, `rule_approval_sha256s: tuple[str,...]`, `qualification_id: str \| None` |
| `ModuleCapability` | `module_id: str`, `state: CapabilityState`, `reason_codes: tuple[str,...]`, `required_fields: tuple[str,...]` |
| `MetricReference` | `metric_id: str`, `version: str` |
| `DimensionRow` | `window: DateWindow`, `group_by: tuple[str,...]`, `dimensions: FactDimensions | None`, `metrics: tuple[MetricValue,...]`；空 `group_by`/空 dimensions 表示整个绑定窗口的总计，非空分组只解释列出的维度 |
| `ModuleView` | `module_id: str`, `capability: ModuleCapability`, `metric_references: tuple[MetricReference,...]`, `rows: tuple[DimensionRow,...]` |
| `ChapterView` | `chapter_id: int`, `title: str`, `modules: tuple[ModuleView,...]` |
| `Conclusion` | `conclusion_id: str`, `kind: ConclusionKind`, `metric_references: tuple[MetricReference,...]`, `window: DateWindow`, `limitations: tuple[str,...]` |
| `ReportViewModel` | `snapshot_id: str`, `manifest_sha256: str`, `request: ReportRequest`, `coverage: CoverageResult`, `metric_versions: tuple[DependencyVersion,...]`, `chapters: tuple[ChapterView,...]`, `conclusions: tuple[Conclusion,...]` |
| `AuthorizedReadScope` | `institution_ids: tuple[str,...]`, `detail_allowed: bool`, `actor_ref: str` |
| `DetailQuery` | `filters: ReportFilters`, `after_fact_id: str \| None`, `page_size: int` |
| `DetailRow` | `fact_id: str`, `dimensions: FactDimensions`, `kind: TransactionKind`, `confirmed_event_utc: datetime \| None`, `amount: Decimal`, `status: TransactionStatus` |
| `DetailPage` | `snapshot_id: str`, `scope: AuthorizedReadScope`, `query: DetailQuery`, `rows: tuple[DetailRow,...]`, `next_fact_id: str \| None` |
| `CardGroupPage` | `snapshot_id: str`, `scope: AuthorizedReadScope`, `query: DetailQuery`, `rows: tuple[CardGroupCell,...]`, `next_fact_id: str \| None` |

Coverage is unique per batch unit. Missing input IDs require unavailable; empty cells cannot prove
complete/continuous coverage. Complete current/base periods require exact selected source/date/institution
coverage and passing quality evidence from the coverage builder; these booleans are outputs, not user
approval flags. Quarantine, missing days, missing institutions, inadequate observation cutoff and source
failure must retain explicit restrictions. Capability receipts are closed fields, not generic flags.
Unverified wallet/issuer/country/MADA/FX/complete-3DS/card-identity/event modules remain unavailable.

Chapter IDs are exactly 1–8 in order, retained even when modules are unavailable. Module IDs are unique
throughout a model. Each metric reference must bind the model's `metric:<id>` version dependencies;
dimension rows must reference declared module metrics and the same currency, request institutions
and every allowlisted dimension in current/comparison periods. An unavailable module has no rows. `ConclusionKind` = `fact` /
`needs_review`; conclusions have nonempty versioned metric references, an exact request window, and
safe limitation codes. Each reference must have a numeric metric row in that conclusion window.
`needs_review` requires limitations. Dimensions/filters are inherited from the
same report request. The ID selects an evidence-linked narrative later; no free-text causal/fraud claim
or new numeric conclusion appears here. Public model fields contain no card group or record DTO.

Authorized scopes are explicit nonempty institution sets; actor is an opaque reference, never a name
or credential. Detail/card pages are separate, `repr=False`, snapshot-pinned and include the exact scope
and query. `detail_allowed=False`, scope mismatch and page overrun fail closed. Page size is positive;
the read implementation additionally requires approved limits configuration for rows/date windows;
missing configuration rejects with `LIMIT_UNCONFIGURED`. This contract sets no business limit.
Detail fact cursors are lowercase digest IDs, ascending with exclusive `after_fact_id`; returned next
cursor equals the final fact ID when more rows exist. Card-group cursors use SHA256 of canonical JSON
`{"domain":"cardbi.card-group-cursor.v1","snapshot_id":ID,"masked_card_group":GROUP,"dimensions":DIMENSIONS}`;
the read implementation sorts by that cursor and binds it to the pinned query/scope. Neither page
means export authorization. Leadership ReportViewModel never contains either detail page.

## Snapshot identity, stage evidence and publication fields

`report_snapshot.py` fixes:

| DTO | Complete fields |
|---|---|
| `QualificationRecord` | `qualification_id: str`, `campaign_id: str`, `campaign_manifest_sha256: str`, `task7_ready_sha256: str`, `task9_handoff_sha256: str`, `eligible_inputs: tuple[InputSelection,...]`, `source_time_state: SourceTimeState`, `confirmed_source_timezone: str \| None` |
| `BuildIdentity` | `snapshot_id: str`, `report_id: str`, `manifest_sha256: str`, `request_sha256: str`, `build_sequence: int` |
| `BuildEvidence` | `identity: BuildIdentity`, `state: BuildState`, `completed_stages: tuple[BuildStage,...]`, `stage_digests: tuple[str,...]`, `safe_failure_code: str \| None` |
| `ValidationProof` | `snapshot_id: str`, `manifest_sha256: str`, `layer_digests: tuple[str,...]`, `reconciliation_sha256: str`, `passed: bool` |
| `FrozenSnapshot` | `identity: BuildIdentity`, `content_sha256: str`, `model: ReportViewModel` |
| `PublicationExpectation` | `snapshot_id: str \| None`, `revision: int` |
| `PublicationResult` | `report_id: str`, `snapshot_id: str`, `revision: int`, `audit_sha256: str` |
| `PublicationEvidence` | `audit_result: PublicationResult \| None`, `current_pointer: PublicationExpectation`, `frozen_content_sha256: str \| None`, `contradictory: bool` |
| `PublishedReport` | `snapshot: FrozenSnapshot \| None`, `state: CapabilityState`, `reason_codes: tuple[str,...]` |

`request_sha256(request)` hashes canonical JSON
`{"domain":"cardbi.report-request.v1","request":FULL_NORMALIZED_REQUEST}`.
`snapshot_identity(manifest, request) -> str` first verifies the manifest, then hashes canonical JSON
`{"domain":"cardbi.report-snapshot.v1","contract_version":"cardbi.report-input.v1",`
`"manifest_sha256":DIGEST,"request":FULL_NORMALIZED_REQUEST,"dependencies":NORMALIZED_DEPENDENCIES}`.
Every request field, comparison window and filter is included; dependency kind, version and digest are
included. The manifest already binds cutoff, source-time state and qualification. Publication sequence
does not change the content-derived snapshot ID. Constructor shape does not prove that the ID was
derived correctly; the build repository must recompute it against the verified manifest and request.

Build states = pending/building/validated/frozen/failed; publication is a separate audit, never a sixth
build state. Completed stages are a prefix of `(dwd,dws,ads,validation)` (`BuildStage`), paired positionally
with stage digests. Pending has no completed stages; validated/frozen require all four. Only failed
state has a non-null safe failure code. DWD digest is its canonical typed result with `facts_sha256`
excluded and domain `cardbi.report-dwd.v1`; DWS is likewise its result without `dws_sha256` and domain
`cardbi.report-dws.v1`. For both use `{domain:...,result:...}`. Builders sort DWD facts by row version and
lineage by input ID/row ID; DWS cells by the full dimension tuple, card cells by group/full dimensions,
totals by metric/version/currency. A result is paired with its one BuildIdentity in the repository;
its stage audit must bind snapshot, manifest and result digest, never only a mutable row pointer.

ADS/content digest is SHA256 of canonical `{"domain":"cardbi.report-content.v1","model":MODEL}`;
FrozenSnapshot verifies that digest, snapshot/manifest/report binding and request digest. Ordered
chapters/modules/conclusions preserve presentation order. Monetary Decimal fields encode with two
places; ratios keep precision. The validation stage digest is the reconciliation receipt digest.
`ValidationProof.layer_digests` is exactly `(DWD,DWS,ADS)`; proof binds snapshot and manifest and its
reconciliation digest. Repository validation additionally verifies actual stored stages and passed
proof; a caller-supplied `passed=True` alone never authorizes freeze.

Unpublished pointer is `(None,0)`; an existing pointer has a digest and revision ≥1. Publishing checks
expected pointer and build sequence, then records an exact audit and advances the pointer in a short
DML transaction. Unknown outcome is inspected by exact report/snapshot audit and current pointer.
An exact historical audit remains valid after a newer pointer; contradictory evidence must be flagged
and refused, not retried blindly. A present audit without frozen content cannot be noncontradictory.
No published snapshot means `PublishedReport(None, unavailable, reasons)`; available/degraded requires
a FrozenSnapshot previously proven published by the repository. Any failure retains the previous
published report. Immutable manifests/models/frozen content are replaced only by new identities.

## Round 3 qualification handoff

The qualification reader returns only reviewed Round 3 Task 9 evidence: qualification/campaign reference,
exact campaign manifest digest, Task 7 READY evidence digest, Task 9 handoff digest, exact eligible
InputSelections, and explicit source-time state/approved timezone. Hash references are to retained
reviewed receipts, not fabricated IDs. Missing/unverified receipts return None or a safe rejection.
Eligible inputs must exactly bind source/institution/date, input ID, run and RAW/content digests;
the requested manifest must be an explicitly selected subset of those exact eligible inputs, with
matching source-time evidence. A DTO constructor, environment flag, campaign completion, ingestion
attachment, or synthetic test receipt cannot establish qualification. Production repositories must
refuse synthetic mode and unresolved qualification; official SmartBI requests remain governed by P0.

## Frozen ports

These Protocols have no implementation and perform no DB/CLI operation. Parameters are explicit;
only `PublicationRepository.resolve` has the specified optional historical snapshot default.

```python
class FixedInputReader(Protocol):
    def read(self, manifest: ReportInputManifest) -> FixedInputBundle: ...

class QualificationReader(Protocol):
    def get(self, qualification_id: str) -> QualificationRecord | None: ...

class SnapshotBuildRepository(Protocol):
    def begin(self, manifest: ReportInputManifest, request: ReportRequest) -> BuildEvidence: ...
    def inspect_build(self, snapshot_id: str) -> BuildEvidence | None: ...
    def store_dwd(self, identity: BuildIdentity, result: DwdResult) -> None: ...
    def store_dws(self, identity: BuildIdentity, result: DwsResult) -> None: ...
    def store_ads(self, identity: BuildIdentity, model: ReportViewModel) -> None: ...
    def validate(self, identity: BuildIdentity, proof: ValidationProof) -> BuildEvidence: ...
    def freeze(self, identity: BuildIdentity, proof: ValidationProof) -> FrozenSnapshot: ...
    def record_failure(self, identity: BuildIdentity, safe_code: str) -> None: ...

class PublicationRepository(Protocol):
    def publish(self, snapshot: FrozenSnapshot, expected: PublicationExpectation) -> PublicationResult: ...
    def inspect_publication(self, report_id: str, snapshot_id: str) -> PublicationEvidence: ...
    def resolve(self, report_id: str, snapshot_id: str | None = None) -> PublishedReport: ...

class PublishedDetailReader(Protocol):
    def details(self, snapshot_id: str, scope: AuthorizedReadScope, query: DetailQuery) -> DetailPage: ...
    def card_groups(self, snapshot_id: str, scope: AuthorizedReadScope, query: DetailQuery) -> CardGroupPage: ...
```

Adapters must use the same BuildIdentity for DWD/DWS/ADS, verify manifest/qualification before real
building, verify stage hashes/proof before freeze, and independently prove publication before any
read. Reads pin snapshot/scope/query throughout the page. These obligations cannot be implemented by
a Protocol or inferred from value DTOs; no adapter, migration or later task is included in S0.

## Safe codes and verification status

Closed allowlist (also `SafeCode` in report_input):

```text
INVALID_CONTRACT INVALID_ID INVALID_DIGEST DIGEST_MISMATCH INVALID_TIME INVALID_WINDOW
INVALID_MONEY INVALID_COUNT MUTABLE_VALUE DUPLICATE_INPUT DUPLICATE_DEPENDENCY
MISSING_EVIDENCE UNQUALIFIED_INPUT TIMEZONE_UNCONFIRMED COVERAGE_INCOMPLETE
COMPARISON_INCOMPLETE SOURCE_UNAVAILABLE MAPPING_UNAVAILABLE EVENT_UNAVAILABLE
BUCKET_UNAPPROVED RULE_UNAPPROVED ZERO_DENOMINATOR INPUT_MISMATCH MEMBER_MISMATCH
CONFLICTING_VERSION RECONCILIATION_FAILED BUILD_FAILED VALIDATION_FAILED PUBLICATION_FAILED
PUBLICATION_CONFLICT COMMIT_UNKNOWN NOT_PUBLISHED UNAUTHORIZED LIMIT_UNCONFIGURED
LIMIT_EXCEEDED UNKNOWN_DIMENSION PARTIAL_QUARANTINE OBSERVATION_INCOMPLETE
```

Errors expose only their code; unknown error messages are replaced by INVALID_CONTRACT. No row,
path, DSN, credentials or underlying exception is included in error text/repr. Sensitive internal
records, receipts, card groups, detail scopes/pages use `repr=False`. Serialization of internal DTOs
is an internal evidence operation, not permission to expose them in API/logs.

`tests/helpers/report_snapshots.py` is visibly synthetic, uses unrelated dates/labels and no sample
production metric values. Tests cover canonical bytes/hash/order/immutability, duplicate ambiguity,
IDs, UTC, money, missing/zero, request identity, frozen fields/enums, lineage/counts, public privacy,
qualification/stage/publication boundaries, scoped pagination and runtime import isolation.

RED and GREEN: `python -m pytest tests/contract/test_report_snapshot_contract.py -q` — **DEFERRED**.
No pytest, ruff, mypy, DB, Docker, SmartBI, network or execution scripts were run for this task.
Future unified verification may observe RED in a temporary isolated pre-implementation revision;
never rewrite source history. Static self-review and `git diff --check` do not establish runtime
acceptance. No DB/migration changed; rollback is removal/revert of this additive S0 commit before
dependent implementations use it. Later changes to these frozen fields require explicit contract review.
