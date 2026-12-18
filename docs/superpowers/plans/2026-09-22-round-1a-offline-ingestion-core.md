# Round 1A Offline Ingestion Core Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a deterministic, offline, test-first ingestion core for `刷卡交易订单2` that validates the exact source schema, rejects incomplete batches, parses approved types, classifies duplicates/conflicts/quarantine, and emits an immutable input-version candidate without SmartBI or MySQL access.

**Architecture:** The existing RAW verifier remains the trust boundary for package integrity. A new `card_order2` package consumes `VerifiedRawPackage`, reads only the stable UTF-8 contract files, validates CLI row controls and the exact 29-column profile, parses rows into immutable typed records, applies batch and security gates, classifies row groups, and derives a deterministic candidate manifest. Each stage exposes a small immutable interface so Round 1B can persist results without moving parsing or business rules into database code.

**Tech Stack:** Python 3.14, standard-library `csv`, `datetime`, `decimal`, `hashlib`, `json`, Pydantic 2.13.5 for existing RAW contracts, pytest 9.1.1, Ruff 0.15.6, mypy 1.19.1.

**Spec:** `docs/superpowers/specs/2026-09-22-round-1a-offline-ingestion-core-design.md`

## Global Constraints

- Consume only RAW Package Contract v1 packages that have already passed `verify_raw_package`; do not call SmartBI or bypass the RAW verifier.
- Implement only `刷卡交易订单2` / `card_order2.v1`; chargeback, fraud, BIN, response-code, wallet, metrics, API, pages, and reports remain out of scope.
- One batch is exactly one `source_resource_id × institution_id × business_date`, with business time interpreted in `Asia/Shanghai`.
- The exact 29-column header and order are mandatory; missing, extra, duplicated, or reordered columns reject the batch.
- Contract `data.csv` is UTF-8. Do not add GBK fallback. Round 2 owns explicit GBK/GB18030 source decoding and source-byte preservation.
- `交易金额` and `3DS费用` use `Decimal`, accept confirmed two-decimal values plus canonical zero text, never use binary float, and never silently round.
- `交易状态` accepts only `成功` and `失败`.
- Identifiers remain exact strings. Do not parse scientific notation, strip leading zeroes, infer hidden digits, or use `系统参考号` as a fallback key.
- A full unmasked PAN is a batch-level security rejection. Sensitive field values, raw rows, and local paths must never appear in public errors, logs, test IDs, or snapshots.
- Row-level candidate key: `source_resource_id + institution_id + system_trace_no`; blank trace numbers are quarantined.
- Same-key identical rows are duplicates. Same-key different rows are conflicts, and every row in that key group is conflict evidence.
- Any conflict or quarantine prevents a committable candidate. A verified zero-row batch with `rowCount == totalRows == 0` is a valid deterministic candidate.
- Preserve all RAW evidence. Production code must not write, rename, clean, or replace files in a verified package.
- Use TDD for every behavior. No real CSV, credentials, full PAN, real authorization code, or production identifier may enter the repository.
- Do not add runtime dependencies in Round 1A.

## Review Focus

- A CSV record with too few or too many fields must reject the batch safely, rather than shifting sensitive values into the wrong columns; Task 3 pins this behavior.
- A syntactically valid timestamp during a China DST-history edge or with seconds included must be handled strictly according to the approved minute format and timezone; Task 2 pins strict parsing and UTC conversion.
- A candidate-key group containing both exact duplicates and a conflicting version must classify every row as conflict evidence, not leave one accepted or duplicate; Task 4 pins this behavior.
- A valid zero-row package must produce a stable committable candidate with an empty accepted-record digest, while `rowCount != totalRows` remains rejected; Tasks 1 and 5 pin this behavior.
- Extremely long numeric/identifier text within the package byte limit must not trigger float conversion, unbounded error output, or quadratic grouping behavior; Tasks 2, 4, and 6 pin bounded safe handling.

---

## File Structure

Create the following focused package:

```text
src/cardbi/ingestion/card_order2/
├── __init__.py          # approved public Round 1A surface
├── schema.py            # exact column profile and stable rule-version constants
├── models.py            # immutable records, issues, classifications, results
├── controls.py          # safe cli-result.json rowCount/totalRows extraction
├── parsing.py           # strict CSV row, time, money, status, currency parsing
├── validation.py        # schema, batch coverage, row width, and PAN security gates
├── deduplication.py     # deterministic candidate-key grouping/classification
├── input_version.py     # deterministic accepted-row and candidate digests
└── pipeline.py          # orchestration from VerifiedRawPackage to result
```

Tests and synthetic fixtures:

```text
tests/unit/card_order2/
├── test_schema_and_controls.py
├── test_parsing.py
├── test_validation.py
├── test_deduplication.py
└── test_input_version.py
tests/contract/test_card_order2_ingestion.py
tests/fixtures/card_order2_v1/README.md
```

Do not commit a large CSV fixture. Contract tests build small packages under `tmp_path` using a
single synthetic builder in `tests/contract/test_card_order2_ingestion.py`.

### Task 1: Exact Schema and Safe CLI Row Controls

**Files:**
- Create: `src/cardbi/ingestion/card_order2/__init__.py`
- Create: `src/cardbi/ingestion/card_order2/schema.py`
- Create: `src/cardbi/ingestion/card_order2/controls.py`
- Create: `tests/unit/card_order2/test_schema_and_controls.py`

**Interfaces:**
- Consumes: `VerifiedRawPackage.paths.cli_result`, `VerifiedRawPackage.manifest.columns`, and `VerifiedRawPackage.parsed_row_count`.
- Produces: `CARD_ORDER2_COLUMNS: tuple[str, ...]`, `CARD_ORDER2_COLUMN_INDEX: Mapping[str, int]`, `CARD_ORDER2_SCHEMA_VERSION`, `CARD_ORDER2_PARSER_VERSION`, `CARD_ORDER2_DEDUP_VERSION`, `SourceRowControls`, `read_source_row_controls(path: Path) -> SourceRowControls`, and `validate_card_order2_columns(columns: tuple[str, ...]) -> None`.

- [ ] **Step 1: Write failing exact-schema tests**

```python
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_COLUMNS,
    CardOrder2SchemaError,
    validate_card_order2_columns,
)


def test_exact_29_column_profile_is_accepted() -> None:
    assert len(CARD_ORDER2_COLUMNS) == 29
    validate_card_order2_columns(CARD_ORDER2_COLUMNS)


def test_reordered_or_extra_columns_are_rejected_without_echoing_names() -> None:
    reordered = (CARD_ORDER2_COLUMNS[1], CARD_ORDER2_COLUMNS[0], *CARD_ORDER2_COLUMNS[2:])
    for columns in (reordered, (*CARD_ORDER2_COLUMNS, "sensitive-extra")):
        with pytest.raises(CardOrder2SchemaError) as exc_info:
            validate_card_order2_columns(tuple(columns))
        assert str(exc_info.value) == "card_order2.v1 columns do not match"
        assert "sensitive-extra" not in str(exc_info.value)
```

- [ ] **Step 2: Run the schema tests and observe the expected import failure**

Run: `python -m pytest tests/unit/card_order2/test_schema_and_controls.py -v`

Expected: FAIL because `cardbi.ingestion.card_order2.schema` does not exist.

- [ ] **Step 3: Implement the exact schema and version constants**

Define the tuple directly so the executor does not transliterate or reorder a Chinese heading.
Use explicit stable versions:

```python
CARD_ORDER2_COLUMNS = (
    "交易时间",
    "系统流水号",
    "系统参考号",
    "第三方订单号",
    "机构编号",
    "机构名称",
    "支付通道id",
    "支付通道名称",
    "支付类型id",
    "支付类型名称",
    "所属渠道id",
    "所属渠道",
    "商户号",
    "商户名称",
    "交易类型",
    "卡类型",
    "商户币种",
    "交易金额",
    "交易状态",
    "授权码",
    "卡号前六位",
    "卡号",
    "金额区间",
    "3DS费用",
    "3DS交易标签",
    "支付通道响应码",
    "响应信息描述",
    "风控响应码",
    "风控响应描述信息",
)
CARD_ORDER2_COLUMN_INDEX = MappingProxyType(
    {name: index for index, name in enumerate(CARD_ORDER2_COLUMNS)}
)
CARD_ORDER2_SCHEMA_VERSION = "card_order2.v1"
CARD_ORDER2_PARSER_VERSION = "card_order2.parser.v1"
CARD_ORDER2_DEDUP_VERSION = "card_order2.dedup.v1"


class CardOrder2SchemaError(ValueError):
    """Raised without echoing rejected source columns."""


def validate_card_order2_columns(columns: tuple[str, ...]) -> None:
    if type(columns) is not tuple or columns != CARD_ORDER2_COLUMNS:
        raise CardOrder2SchemaError("card_order2.v1 columns do not match")
```

- [ ] **Step 4: Write failing source-control tests**

```python
def test_source_controls_accept_exact_nonnegative_integers(tmp_path: Path) -> None:
    path = tmp_path / "cli-result.json"
    path.write_text('{"rowCount":37069,"totalRows":37069,"ignored":"safe"}', encoding="utf-8")
    assert read_source_row_controls(path) == SourceRowControls(
        returned_rows=37069,
        total_rows=37069,
    )


@pytest.mark.parametrize(
    "payload",
    [
        '{}',
        '{"rowCount":1000}',
        '{"rowCount":true,"totalRows":1}',
        '{"rowCount":1,"totalRows":"1"}',
        '{"rowCount":-1,"totalRows":1}',
        '[]',
        'not-json',
    ],
)
def test_source_controls_fail_closed_without_echoing_payload(
    tmp_path: Path, payload: str
) -> None:
    path = tmp_path / "cli-result.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(SourceRowControlsError) as exc_info:
        read_source_row_controls(path)
    assert str(exc_info.value) == "source row controls are invalid"
    assert payload not in str(exc_info.value)
```

- [ ] **Step 5: Implement immutable controls and redacted parsing**

```python
@dataclass(frozen=True, slots=True)
class SourceRowControls:
    returned_rows: int
    total_rows: int

    def __post_init__(self) -> None:
        for name, value in (
            ("returned_rows", self.returned_rows),
            ("total_rows", self.total_rows),
        ):
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if self.returned_rows > self.total_rows:
            raise ValueError("returned_rows must not exceed total_rows")


def read_source_row_controls(path: Path) -> SourceRowControls:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError
        return SourceRowControls(
            returned_rows=_strict_nonnegative_integer(raw["rowCount"]),
            total_rows=_strict_nonnegative_integer(raw["totalRows"]),
        )
    except (KeyError, OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as error:
        raise SourceRowControlsError("source row controls are invalid") from error
```

Unknown CLI fields are ignored deliberately; only the two approved integer controls cross into
the ingestion core.

- [ ] **Step 6: Add and pass truncation/zero-row control tests**

Test `1000/37069` as syntactically valid controls that the later batch gate will reject, `0/0` as
valid controls, and `returned_rows > total_rows` as invalid controls. Run:

`python -m pytest tests/unit/card_order2/test_schema_and_controls.py -v`

Expected: PASS.

- [ ] **Step 7: Run local quality gates and commit**

Run:

```powershell
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
```

Commit:

```powershell
git add src/cardbi/ingestion/card_order2 tests/unit/card_order2/test_schema_and_controls.py
git commit -m "feat: define card order source controls"
```

### Task 2: Immutable Typed Row Parsing

**Files:**
- Create: `src/cardbi/ingestion/card_order2/models.py`
- Create: `src/cardbi/ingestion/card_order2/parsing.py`
- Create: `tests/unit/card_order2/test_parsing.py`
- Modify: `src/cardbi/ingestion/card_order2/__init__.py`

**Interfaces:**
- Consumes: `CARD_ORDER2_COLUMNS` and a single `tuple[str, ...]` read from CSV.
- Produces: `TransactionStatus`, `RowIssueCode`, `RowIssue`, `CardOrder2Record`, `parse_card_order2_row(row_number: int, values: tuple[str, ...]) -> CardOrder2Record | RowIssue`, and `canonical_row_digest(values: tuple[str, ...]) -> str`.

- [ ] **Step 1: Write failing tests for confirmed typed fields**

Build rows through a helper that starts from a 29-element synthetic valid row and replaces fields
by index. Assert:

```python
def test_parses_confirmed_time_money_currency_and_status() -> None:
    result = parse_card_order2_row(2, synthetic_row())
    assert isinstance(result, CardOrder2Record)
    assert result.transaction_time_utc.isoformat() == "2026-07-31T16:46:00+00:00"
    assert result.time_precision is TimePrecision.MINUTE
    assert result.amount == Decimal("4682.88")
    assert result.three_ds_fee == Decimal("0.00")
    assert result.currency == "PHP"
    assert result.status is TransactionStatus.SUCCESS
    assert result.system_trace_no == "synthetic-trace-0001"
```

The synthetic row must use invented IDs, an invented merchant, `411111******1111`, and no real
authorization value.

- [ ] **Step 2: Run the focused test and observe failure**

Run: `python -m pytest tests/unit/card_order2/test_parsing.py::test_parses_confirmed_time_money_currency_and_status -v`

Expected: FAIL because parsing interfaces are undefined.

- [ ] **Step 3: Implement immutable row/result models**

Use exact enums and frozen dataclasses:

```python
class TransactionStatus(StrEnum):
    SUCCESS = "成功"
    FAILED = "失败"


class TimePrecision(StrEnum):
    MINUTE = "minute"


class RowIssueCode(StrEnum):
    INVALID_ROW_WIDTH = "INVALID_ROW_WIDTH"
    INVALID_TRANSACTION_TIME = "INVALID_TRANSACTION_TIME"
    INVALID_MONEY = "INVALID_MONEY"
    INVALID_CURRENCY = "INVALID_CURRENCY"
    UNKNOWN_TRANSACTION_STATUS = "UNKNOWN_TRANSACTION_STATUS"
    MISSING_CANDIDATE_KEY = "MISSING_CANDIDATE_KEY"


@dataclass(frozen=True, slots=True)
class RowIssue:
    row_number: int
    code: RowIssueCode


@dataclass(frozen=True, slots=True)
class CardOrder2Record:
    row_number: int
    raw_values: tuple[str, ...]
    transaction_time_text: str
    transaction_time_utc: datetime
    time_precision: TimePrecision
    system_trace_no: str
    institution_id: str
    currency: str
    amount_text: str
    amount: Decimal
    status: TransactionStatus
    three_ds_fee_text: str
    three_ds_fee: Decimal
    canonical_digest: str
```

`RowIssue` contains no source value or message field.

- [ ] **Step 4: Implement strict parsers with safe failure mapping**

Use `datetime.strptime(text, "%Y/%m/%d %H:%M")`, attach `ZoneInfo("Asia/Shanghai")`, and convert to
`timezone.utc`. Reject leading/trailing whitespace and alternative shapes such as seconds or ISO
timestamps. Parse money only after a full-match regex that permits canonical `0`, ordinary
two-decimal text, or correctly grouped thousands; convert with `Decimal(text.replace(",", ""))`,
require a nonnegative finite value and exponent `-2` after quantizing only canonical zero to
`Decimal("0.00")`. Never round nonzero input.

Currency must full-match `[A-Z]{3}`. Map statuses through `TransactionStatus`; do not echo rejected
values. A blank trace returns `MISSING_CANDIDATE_KEY`. Preserve all 29 strings exactly in
`raw_values`.

Canonical digest implementation:

```python
def canonical_row_digest(values: tuple[str, ...]) -> str:
    payload = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
```

- [ ] **Step 5: Add strict negative tests**

Parametrize and assert exact safe issue codes for:

- timestamps with seconds, timezone suffix, impossible dates, whitespace, and empty text;
- money `-1.00`, `1.2`, `1.234`, `1,00.00`, `NaN`, `Infinity`, `1E3`, empty text, and a 10,000-digit
  value;
- lowercase or non-three-character currency;
- blank/unknown statuses;
- blank trace number;
- rows of 28 and 30 fields.

Also assert no rejected source text appears in `repr(issue)` or `str(issue)`.

- [ ] **Step 6: Run parser tests and quality gates**

Run:

```powershell
python -m pytest tests/unit/card_order2/test_parsing.py -v
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
```

Expected: PASS.

- [ ] **Step 7: Commit**

```powershell
git add src/cardbi/ingestion/card_order2 tests/unit/card_order2/test_parsing.py
git commit -m "feat: parse card order rows strictly"
```

### Task 3: Batch Coverage, CSV Shape, and PAN Security Gates

**Files:**
- Create: `src/cardbi/ingestion/card_order2/validation.py`
- Create: `tests/unit/card_order2/test_validation.py`
- Modify: `src/cardbi/ingestion/card_order2/models.py`
- Modify: `src/cardbi/ingestion/card_order2/__init__.py`

**Interfaces:**
- Consumes: `BatchIdentity`, `SourceRowControls`, manifest/verified row counts, CSV header/rows, and parsed `CardOrder2Record | RowIssue` values.
- Produces: `BatchRejectionCode`, `CardOrder2BatchRejected`, `validate_row_controls(...) -> None`, `validate_batch_coverage(batch: BatchIdentity, records: tuple[CardOrder2Record, ...]) -> None`, `contains_prohibited_pan(card_text: str) -> bool`, `validate_no_prohibited_pan(records: tuple[CardOrder2Record, ...]) -> None`, and `read_card_order2_csv(path: Path) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]`.

- [ ] **Step 1: Write failing row-control and coverage tests**

```python
def test_rejects_limited_cli_result_even_when_csv_matches_returned_rows() -> None:
    with pytest.raises(CardOrder2BatchRejected) as exc_info:
        validate_row_controls(
            controls=SourceRowControls(returned_rows=1000, total_rows=37069),
            manifest_rows=1000,
            parsed_rows=1000,
        )
    assert exc_info.value.code is BatchRejectionCode.TRUNCATED_BATCH


def test_rejects_institution_or_china_business_date_mismatch() -> None:
    batch = BatchIdentity("resource.synthetic.card-order-2", "institution.synthetic.a", date(2026, 8, 1))
    wrong_institution = valid_record(institution_id="institution.synthetic.b")
    wrong_date = valid_record(transaction_time_utc=datetime(2026, 8, 1, 16, 1, tzinfo=timezone.utc))
    for record in (wrong_institution, wrong_date):
        with pytest.raises(CardOrder2BatchRejected):
            validate_batch_coverage(batch, (record,))
```

The wrong-date UTC value maps to 2026-08-02 in `Asia/Shanghai`.

- [ ] **Step 2: Run the focused tests and observe failure**

Run: `python -m pytest tests/unit/card_order2/test_validation.py -v`

Expected: FAIL because validation interfaces are undefined.

- [ ] **Step 3: Implement safe batch rejection types and controls**

```python
class BatchRejectionCode(StrEnum):
    SCHEMA_DRIFT = "SCHEMA_DRIFT"
    INVALID_CSV = "INVALID_CSV"
    TRUNCATED_BATCH = "TRUNCATED_BATCH"
    INSTITUTION_MISMATCH = "INSTITUTION_MISMATCH"
    BUSINESS_DATE_MISMATCH = "BUSINESS_DATE_MISMATCH"
    PROHIBITED_CARD_DATA = "PROHIBITED_CARD_DATA"


class CardOrder2BatchRejected(ValueError):
    def __init__(self, code: BatchRejectionCode) -> None:
        self.code = code
        super().__init__(code.value)
```

`validate_row_controls` requires all four counts to agree:

```python
if not (
    controls.returned_rows
    == controls.total_rows
    == manifest_rows
    == parsed_rows
):
    raise CardOrder2BatchRejected(BatchRejectionCode.TRUNCATED_BATCH)
```

This accepts `0 == 0 == 0 == 0`.

- [ ] **Step 4: Implement strict CSV width and coverage validation**

Read with `csv.reader(..., strict=True)` using UTF-8 and `newline=""`. Return immutable tuples.
Translate Unicode, CSV, and I/O failures to `CardOrder2BatchRejected(INVALID_CSV)` without paths or
row contents. Validate the header through `validate_card_order2_columns`. Reject any row whose
length differs from 29 as `INVALID_CSV` before parsing, preventing column shifting.

Coverage compares exact institution IDs and converts each UTC timestamp back through
`ZoneInfo("Asia/Shanghai")` before comparing its date with `BatchIdentity.business_date`.

- [ ] **Step 5: Implement full-PAN detection only in the `卡号` field**

Normalize only spaces and hyphens, require 12–19 decimal digits, and apply the Luhn checksum.
Masked text containing `*` is not a full PAN. A Luhn-valid synthetic full PAN such as
`<LUHN_VALID_SYNTHETIC_PAN_12_TO_19_DIGITS>` must trigger `PROHIBITED_CARD_DATA`; the masked synthetic
`411111******1111` must not.

Do not return or log the tested card text. Add tests for digits, spaces/hyphens, masked values,
empty values, non-digits, and long token-like strings.

`validate_no_prohibited_pan` reads only
`record.raw_values[CARD_ORDER2_COLUMN_INDEX["卡号"]]` and raises
`CardOrder2BatchRejected(BatchRejectionCode.PROHIBITED_CARD_DATA)` on the first match without
retaining the value in the exception.

- [ ] **Step 6: Add Review Focus tests for CSV width and large values**

Write a temporary UTF-8 CSV with the exact header and one 28-column row, then assert
`INVALID_CSV` and that no cell or path is in the exception. Test a 29-column row containing a
100,000-character non-sensitive description within test limits; it may parse, but the resulting
error/result representation must not duplicate that text.

- [ ] **Step 7: Run tests, full regression, and commit**

Run:

```powershell
python -m pytest tests/unit/card_order2/test_validation.py -v
python -m pytest -q
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
```

Expected: all pass, with the existing POSIX-only skip on Windows still expected.

Commit:

```powershell
git add src/cardbi/ingestion/card_order2 tests/unit/card_order2/test_validation.py
git commit -m "feat: enforce card order batch gates"
```

### Task 4: Deterministic Deduplication, Conflict, and Quarantine Classification

**Files:**
- Create: `src/cardbi/ingestion/card_order2/deduplication.py`
- Create: `tests/unit/card_order2/test_deduplication.py`
- Modify: `src/cardbi/ingestion/card_order2/models.py`
- Modify: `src/cardbi/ingestion/card_order2/__init__.py`

**Interfaces:**
- Consumes: `BatchIdentity`, `tuple[CardOrder2Record | RowIssue, ...]`.
- Produces: `RowClassification`, `ClassifiedRow`, `ClassificationResult`, and `classify_rows(batch: BatchIdentity, rows: tuple[CardOrder2Record | RowIssue, ...]) -> ClassificationResult`.

- [ ] **Step 1: Write failing classification tests**

Cover:

```python
def test_same_key_and_same_content_accepts_one_and_marks_later_rows_duplicate() -> None:
    row = valid_record(row_number=2)
    repeated = replace(row, row_number=3)
    result = classify_rows(BATCH, (row, repeated))
    assert [item.classification for item in result.rows] == [
        RowClassification.ACCEPTED,
        RowClassification.DUPLICATE,
    ]


def test_mixed_duplicate_and_conflicting_key_marks_entire_group_conflict() -> None:
    first = valid_record(row_number=2, amount=Decimal("1.00"))
    duplicate = replace(first, row_number=3)
    conflict = valid_record(row_number=4, amount=Decimal("2.00"), canonical_digest="b" * 64)
    result = classify_rows(BATCH, (first, duplicate, conflict))
    assert all(item.classification is RowClassification.CONFLICT for item in result.rows)
    assert result.accepted_count == 0
    assert result.duplicate_count == 0
    assert result.conflict_count == 3
```

- [ ] **Step 2: Run tests and observe the expected import failure**

Run: `python -m pytest tests/unit/card_order2/test_deduplication.py -v`

Expected: FAIL because deduplication interfaces are undefined.

- [ ] **Step 3: Implement immutable classifications**

```python
class RowClassification(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"
    QUARANTINED = "quarantined"


@dataclass(frozen=True, slots=True)
class ClassifiedRow:
    row_number: int
    classification: RowClassification
    canonical_digest: str | None
    issue_code: RowIssueCode | None


@dataclass(frozen=True, slots=True)
class ClassificationResult:
    rows: tuple[ClassifiedRow, ...]
    accepted_records: tuple[CardOrder2Record, ...]
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int

    @property
    def is_committable(self) -> bool:
        return self.conflict_count == 0 and self.quarantined_count == 0
```

Classified results contain row numbers, digests, and safe issue codes, never raw values.

- [ ] **Step 4: Implement deterministic linear grouping**

Group valid records by `(batch.source_resource_id, batch.institution_id, system_trace_no)` in a
dictionary. Store records in input order. For a group with more than one canonical digest, classify
every member `CONFLICT`. Otherwise accept the lowest row number and classify remaining rows
`DUPLICATE`. Convert every `RowIssue` directly to `QUARANTINED`.

Return `rows` sorted by row number and `accepted_records` sorted by
`(system_trace_no, canonical_digest, row_number)` so candidate generation is deterministic.

- [ ] **Step 5: Add edge and scale tests**

Test empty input, one row, multiple independent keys, reordered input, blank-key `RowIssue`, a
10,000-row single duplicate group, and 10,000 unique very long trace numbers. Assert stable counts
and output ordering. The scale test must complete without embedding trace values in assertion
messages or snapshots.

- [ ] **Step 6: Run tests and gates**

Run:

```powershell
python -m pytest tests/unit/card_order2/test_deduplication.py -v
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
```

Expected: PASS.

- [ ] **Step 7: Commit**

```powershell
git add src/cardbi/ingestion/card_order2 tests/unit/card_order2/test_deduplication.py
git commit -m "feat: classify card order row versions"
```

### Task 5: Deterministic Input-Version Candidate

**Files:**
- Create: `src/cardbi/ingestion/card_order2/input_version.py`
- Create: `tests/unit/card_order2/test_input_version.py`
- Modify: `src/cardbi/ingestion/card_order2/models.py`
- Modify: `src/cardbi/ingestion/card_order2/__init__.py`

**Interfaces:**
- Consumes: `VerifiedRawPackage`, `ClassificationResult`, and the schema/parser/dedup version constants.
- Produces: `InputVersionCandidate`, `InputVersionUnavailable`, and `build_input_version_candidate(package: VerifiedRawPackage, classification: ClassificationResult) -> InputVersionCandidate`.

- [ ] **Step 1: Write failing candidate tests**

Assert identical inputs return equal frozen candidates and a 64-character lowercase SHA-256 ID.
Assert changing the RAW hash, schema/parser/dedup version payload, accepted digest, batch identity,
or any count changes the candidate ID.

Assert conflict or quarantine raises only:

```python
with pytest.raises(InputVersionUnavailable) as exc_info:
    build_input_version_candidate(package, noncommittable_classification)
assert str(exc_info.value) == "classification is not committable"
```

- [ ] **Step 2: Run tests and observe failure**

Run: `python -m pytest tests/unit/card_order2/test_input_version.py -v`

Expected: FAIL because candidate interfaces are undefined.

- [ ] **Step 3: Implement candidate manifest and deterministic hashing**

```python
@dataclass(frozen=True, slots=True)
class InputVersionCandidate:
    input_version_id: str
    batch_identity: BatchIdentity
    run_id: str
    raw_sha256: str
    schema_version: str
    parser_version: str
    dedup_version: str
    accepted_content_sha256: str
    raw_count: int
    parsed_count: int
    accepted_count: int
    duplicate_count: int
    conflict_count: int
    quarantined_count: int
```

Hash accepted record digests in deterministic sorted order using canonical JSON. Hash a second
canonical JSON object containing only the fields above (excluding `input_version_id`) to derive
the candidate ID. Serialize dates as ISO text and use `ensure_ascii=False`, `sort_keys=True`, and
compact separators. Never include local paths or raw field values.

- [ ] **Step 4: Add zero-row and replay tests**

For a verified `zero_rows` package and empty committable classification, assert a candidate exists,
all counts are zero, and the accepted-content digest is stable. Reconstruct equivalent package and
classification objects independently and assert equal candidate IDs.

- [ ] **Step 5: Add immutability and safe representation tests**

Assert frozen assignment fails. Assert `repr(candidate)` contains no package path, card text,
authorization text, order number, merchant number, or trace number.

- [ ] **Step 6: Run tests and gates**

Run:

```powershell
python -m pytest tests/unit/card_order2/test_input_version.py -v
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
```

Expected: PASS.

- [ ] **Step 7: Commit**

```powershell
git add src/cardbi/ingestion/card_order2 tests/unit/card_order2/test_input_version.py
git commit -m "feat: derive deterministic input candidates"
```

### Task 6: End-to-End Offline Pipeline and Contract Replay

**Files:**
- Create: `src/cardbi/ingestion/card_order2/pipeline.py`
- Create: `tests/contract/test_card_order2_ingestion.py`
- Create: `tests/fixtures/card_order2_v1/README.md`
- Modify: `src/cardbi/ingestion/card_order2/__init__.py`
- Modify: `src/cardbi/observability/safe_events.py`
- Modify: `tests/unit/test_safe_events.py`
- Modify: `README.md`
- Modify: `docs/contracts/raw-package-v1.md`

**Interfaces:**
- Consumes: a caller-produced `VerifiedRawPackage` and the interfaces from Tasks 1–5.
- Produces: `CardOrder2IngestionResult`, `ingest_verified_card_order2(package: VerifiedRawPackage) -> CardOrder2IngestionResult`, and safe aggregate observability fields/codes.

- [ ] **Step 1: Write a synthetic RAW-package builder and failing happy-path contract test**

The test builder writes the exact 29-column UTF-8 CSV, synthetic CLI controls, manifest, digest,
and `COMPLETE`, then calls the existing verifier before the new pipeline:

```python
verified = verify_raw_package(root, expected_version=1, max_bytes=1_000_000)
result = ingest_verified_card_order2(verified)

assert result.batch_identity == verified.manifest.batch_identity
assert result.classification.accepted_count == 2
assert result.classification.duplicate_count == 1
assert result.classification.conflict_count == 0
assert result.classification.quarantined_count == 0
assert result.candidate is not None
```

Use generated synthetic values only. The fixture README must state that no real source row may be
copied into fixtures.

- [ ] **Step 2: Run the contract test and observe failure**

Run: `python -m pytest tests/contract/test_card_order2_ingestion.py::test_complete_synthetic_batch_produces_candidate -v`

Expected: FAIL because the pipeline is undefined.

- [ ] **Step 3: Implement one-way orchestration**

```python
@dataclass(frozen=True, slots=True)
class CardOrder2IngestionResult:
    batch_identity: BatchIdentity
    controls: SourceRowControls
    classification: ClassificationResult
    candidate: InputVersionCandidate | None


def ingest_verified_card_order2(package: VerifiedRawPackage) -> CardOrder2IngestionResult:
    validate_card_order2_columns(package.manifest.columns)
    controls = read_source_row_controls(package.paths.cli_result)
    validate_row_controls(
        controls=controls,
        manifest_rows=package.manifest.raw_row_count,
        parsed_rows=package.parsed_row_count,
    )
    header, rows = read_card_order2_csv(package.paths.data)
    validate_card_order2_columns(header)
    parsed = tuple(parse_card_order2_row(index, row) for index, row in enumerate(rows, start=2))
    records = tuple(item for item in parsed if isinstance(item, CardOrder2Record))
    validate_batch_coverage(package.manifest.batch_identity, records)
    validate_no_prohibited_pan(records)
    classification = classify_rows(package.manifest.batch_identity, parsed)
    candidate = (
        build_input_version_candidate(package, classification)
        if classification.is_committable
        else None
    )
    return CardOrder2IngestionResult(
        batch_identity=package.manifest.batch_identity,
        controls=controls,
        classification=classification,
        candidate=candidate,
    )
```

The implementation must read only verified paths, never mutate package files, and translate file
read failures to redacted batch rejection.

- [ ] **Step 4: Add full contract matrix**

Add end-to-end tests for:

- exact success and failure rows;
- valid zero-row package and candidate;
- `1000/37069` truncated controls;
- parsed/manifest/control count disagreement;
- reordered header;
- invalid UTF-8 data;
- 28/30-column rows;
- wrong institution or China business date;
- duplicate-only committable batch;
- conflict noncommittable batch;
- quarantined noncommittable batch;
- multiple currencies with no amount aggregation;
- Luhn-valid synthetic full PAN batch rejection;
- replaying identical package contents with identical identity and rules;
- package files byte-for-byte unchanged before and after ingestion.

- [ ] **Step 5: Extend safe observability without identifiers**

Add aggregate Round 1A stages/codes only. Extend `EventStage` with
`CARD_ORDER2_CLASSIFIED` and `CARD_ORDER2_REJECTED`. Extend `SafeErrorCode` only with the approved
batch-safe codes needed by the pipeline. Add an immutable event factory that exposes run ID, safe
source/institution aliases, business date, stage, duration, and aggregate counts only:

```python
accepted_count: int
duplicate_count: int
conflict_count: int
quarantined_count: int
```

Tests must assert serialized events contain none of the 29 source column values, candidate keys,
paths, DSNs, card text, authorization text, or raw exception messages.

- [ ] **Step 6: Document the implemented boundary**

Update README with the new offline capability and explicit non-capabilities. Update RAW contract
documentation to explain that `cli-result.json` supplies strict `rowCount`/`totalRows` controls for
`card_order2.v1`, unknown fields do not enter the core, and Contract v1 `data.csv` remains UTF-8.
Document that source GBK conversion remains Round 2 work.

- [ ] **Step 7: Run targeted and full verification**

Run each command separately and require its own exit code:

```powershell
python -m pytest tests/contract/test_card_order2_ingestion.py -v
python -m pytest -v
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
git diff --check
```

Then run the repository scan and manually classify every match:

```powershell
rg -n "password|secret|token|authorization|[0-9]{12,19}|\.csv" src tests docs README.md
```

Expected: matches are limited to documentation, fixed contract filenames, explicitly synthetic
masked fixtures, the synthetic negative full-PAN test, and redaction tests. No credential, real
identifier, production CSV, or local temp path is permitted.

- [ ] **Step 8: Prove no forbidden runtime dependency or external access path exists**

Run:

```powershell
rg -n "smartbi|mysql|pymysql|sqlalchemy|fastapi|jinja|subprocess|requests|httpx" src/cardbi/ingestion/card_order2 tests/contract/test_card_order2_ingestion.py
```

Expected: no production import or invocation match. Documentation/test prose may mention forbidden
systems only to assert they are not called.

- [ ] **Step 9: Commit the completed Round 1A slice**

```powershell
git add src/cardbi/ingestion/card_order2 src/cardbi/observability tests README.md docs/contracts/raw-package-v1.md
git commit -m "feat: ingest card order batches offline"
```

## Final Review and Delivery

- [ ] Generate a whole-branch review package from the pre-plan implementation base through `HEAD`.
- [ ] Run an independent spec-compliance review against this plan, the approved design, ADR-0001,
  RAW Package Contract v1, and the CardBI project skill.
- [ ] Run an independent code-quality/security review focused on redaction, deterministic replay,
  candidate-key grouping, CSV shape handling, Unicode, Decimal behavior, and accidental external
  access.
- [ ] Fix every Critical or Important finding through a fresh TDD cycle and re-review the scoped
  fix.
- [ ] Re-run every Task 6 verification command from a clean worktree.
- [ ] Report exact test counts, platform-specific skips, secret-scan classification, commits, and
  the explicit statement that no SmartBI request or MySQL connection occurred.
- [ ] Keep `.idea/`, real CSV files, `.env`, CLI configuration, credentials, and temporary output
  outside every commit.
