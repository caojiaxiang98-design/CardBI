# CardBI Round 1A Offline Ingestion Core Design

**Date:** 2026-09-22  
**Status:** Approved design  
**Source scope:** `刷卡交易订单2` only

## 1. Objective

Round 1A builds the offline ingestion core for the primary transaction source without depending
on SmartBI availability or a MySQL instance. It consumes only RAW Package Contract v1 packages
that have already passed fail-closed verification, validates a versioned `card_order2.v1` schema,
parses and classifies rows, and produces a deterministic immutable input-version candidate for
Round 1B to persist.

Round 1A does not call SmartBI CLI, connect to MySQL, calculate business metrics, or render a
report. Real transaction CSV files are not committed, copied into fixtures, or emitted in test
output.

## 2. Product and source boundary

`刷卡交易订单2` is the only primary transaction fact source in this round. It can eventually
support transaction counts, success and failure rates, trends, institution/channel/merchant
rankings, card-organization views, raw payment-type views, basic 3DS views, time distributions,
per-currency amount bands, raw response-code rankings, BIN6 rankings, and masked-card-group
observations.

It cannot alone reproduce every chapter in the sample HTML. The following remain separate future
sources and are not implemented in Round 1A:

- `刷卡拒付交易订单` for independent chargeback-event analysis;
- `刷卡欺诈交易订单` for independent fraud-event analysis;
- a versioned BIN6/BIN8 dictionary;
- a versioned response-code dictionary.

Chargeback and fraud rows must not be added to primary transaction counts. Until an approved
linkage key exists, CardBI must not claim transaction-level chargeback/fraud rates or precise
row-level linkage. Wallet type, issuer, country, card product, and categorized failure reasons
remain unavailable when their required fields or approved mappings do not exist.

## 3. Batch contract

For `刷卡交易订单2`, one CSV represents exactly:

```text
one source_resource_id × one institution_id × one business_date
```

The batch identity is:

```text
source_resource_id + institution_id + business_date
```

The connector in a later round must enforce equal start and end dates. A file may contain many
channels, merchants, payment types, card types, and currencies, but every row must match the
declared institution and China business date.

The CLI-reported `totalRows` is a required batch control. CSV parsed rows must equal `totalRows`.
`rowCount < totalRows`, including a query limited to the first 1,000 rows, is a truncated batch
and must be rejected. A source file independently observed with 37,069 rows is evidence for the
known AUB control total, but no real row content becomes a repository fixture.

Other SmartBI views must define their own smallest identifiable replay unit. CardBI must not
assume every view supports the same institution and date parameters.

## 4. Processing architecture

```text
verified RAW Package v1
        ↓
card_order2.v1 exact schema validation
        ↓
raw field reader
        ↓
normalization and typed parsing
        ↓
batch coverage validation
        ↓
quarantine / duplicate / conflict classification
        ↓
immutable InputVersionCandidate
```

The implementation is split into cohesive units:

- **Schema:** owns the exact source columns, order, encoding boundary, and schema version.
- **Parser:** converts raw strings into typed records while retaining auditable original text.
- **Validation:** enforces institution, business-date, status, currency, money, and completeness
  rules.
- **Staging:** owns one run's immutable parsed rows and findings without modifying RAW evidence.
- **Deduplication:** classifies accepted, duplicate, conflict, and quarantined rows.
- **Input version:** derives a deterministic candidate identity and manifest from fixed evidence
  and rule versions.
- **Result:** exposes immutable counts, safe error codes, and classified evidence for Round 1B.

Infrastructure-specific SmartBI and MySQL implementations may depend on these interfaces. The
offline ingestion core must not import a CLI client, SQLAlchemy, a MySQL driver, FastAPI, Jinja2,
or report code.

## 5. `card_order2.v1` source schema

The schema contains exactly these 29 columns in this order:

1. `交易时间`
2. `系统流水号`
3. `系统参考号`
4. `第三方订单号`
5. `机构编号`
6. `机构名称`
7. `支付通道id`
8. `支付通道名称`
9. `支付类型id`
10. `支付类型名称`
11. `所属渠道id`
12. `所属渠道`
13. `商户号`
14. `商户名称`
15. `交易类型`
16. `卡类型`
17. `商户币种`
18. `交易金额`
19. `交易状态`
20. `授权码`
21. `卡号前六位`
22. `卡号`
23. `金额区间`
24. `3DS费用`
25. `3DS交易标签`
26. `支付通道响应码`
27. `响应信息描述`
28. `风控响应码`
29. `风控响应描述信息`

Missing, unknown, duplicated, or reordered columns are schema drift and reject the batch.

### 5.1 Time

`交易时间` accepts the confirmed minute-precision shape `yyyy/M/d H:mm`. CardBI interprets it in
`Asia/Shanghai`, preserves the source text and source precision, and stores a timezone-aware UTC
value. Canonical seconds are `00`; CardBI does not claim that the source supplied second-level
precision. The resulting China calendar date must equal the declared `business_date`.

### 5.2 Money and currency

`交易金额` and `3DS费用` use `Decimal`, never binary floating point. They have exactly two decimal
places after canonical parsing. Input may contain thousands separators and may use an equivalent
zero representation, but CardBI must not silently round excess scale. Invalid, blank, negative,
or out-of-contract values are quarantined. The original amount text is retained for audit.

`商户币种` is preserved as an uppercase three-character currency code. Blank or invalid-format
codes are quarantined. Multiple currencies may coexist in a file, but amounts remain separated by
currency. Round 1A performs no FX conversion or cross-currency aggregation.

### 5.3 Status and identifiers

The allowed `交易状态` values are exactly `成功` and `失败`. Blank or unknown values are enum drift
and are quarantined; they are not coerced to failure.

All IDs, order numbers, trace/reference numbers, merchant numbers, and response codes remain
strings. CardBI does not parse scientific notation, remove leading zeroes, infer hidden digits, or
convert display-formatted identifiers to floating point.

The row-level candidate key is:

```text
source_resource_id + institution_id + system_trace_no
```

The source provides a complete system trace number; any asterisks shown during design discussion
were manual redaction only. A blank `系统流水号` is quarantined. `系统参考号` must not automatically
replace a missing trace number.

Names, descriptions, transaction/card types, amount bands, and 3DS labels remain source strings
in this round. Round 1A does not invent enum mappings from one observed example.

### 5.4 Encoding

The observed SmartBI export uses GBK/GB18030, while RAW Package Contract v1 requires UTF-8
`data.csv`. Round 1A consumes only the UTF-8 contract representation and must fail rather than
misread GBK bytes as UTF-8.

Round 2 must explicitly decode the SmartBI export and encode the canonical contract CSV as UTF-8,
record the source encoding and conversion outcome, and define how unchanged source bytes are kept
as acquisition evidence. It must not overwrite the source file silently.

## 6. Classification and deduplication

Each parsed row receives one classification:

| Classification | Meaning | Eligible for candidate input |
|---|---|---:|
| `accepted` | Complete candidate key, valid fields, no conflict | Yes |
| `duplicate` | Same candidate key and identical canonical row | No; retain duplicate evidence/count |
| `conflict` | Same candidate key but different canonical content | No; retain every version |
| `quarantined` | Missing key, field parse error, or enum drift | No |

A batch-level failure is `batch_rejected`. It applies to schema drift, truncation, invalid RAW
evidence, multiple or mismatched institutions/dates, prohibited card data, or another hard
contract violation. Institution or business-date mismatch is always batch-level rejection, not
row-level quarantine.

Any conflict prevents a committable input-version candidate. Any quarantined row produces a
degraded result and, by default, also prevents a committable candidate. Round 1A does not choose a
winner among conflicts or hide quarantined rows to achieve a successful count.

## 7. Sensitive-data policy

Authorization codes, card values, order numbers, merchant numbers, and trace numbers must not
enter logs, public errors, test names, snapshots, or assertion output. The full original row and
local file path are also prohibited from errors.

If `卡号` contains a full unmasked PAN, the row is security-quarantined and the whole batch is not
committable. Synthetic tests may use explicitly synthetic masked values and generated identifiers
only; they must not copy real transaction content.

The parser emits stable safe codes such as:

- `SCHEMA_DRIFT`
- `TRUNCATED_BATCH`
- `INSTITUTION_MISMATCH`
- `BUSINESS_DATE_MISMATCH`
- `INVALID_MONEY`
- `UNKNOWN_TRANSACTION_STATUS`
- `MISSING_CANDIDATE_KEY`
- `ROW_CONFLICT`
- `PROHIBITED_CARD_DATA`

## 8. Input-version candidate

An `InputVersionCandidate` is an immutable, deterministic value object, not a database commit. It
binds at least:

- batch identity;
- RAW package SHA-256;
- `card_order2.v1` schema version;
- parser/validation rule version;
- deduplication rule version;
- digest of accepted canonical records;
- raw, parsed, accepted, duplicate, conflict, and quarantined counts;
- China business date;
- source run and RAW lineage identity.

Replaying the same RAW package under the same rules must produce the same classifications, counts,
content digest, and candidate identity. Rule or schema changes produce a new version rather than
overwriting a prior definition.

## 9. Tests and acceptance

Tests use small synthetic UTF-8 RAW packages and cover:

- the exact 29-column header and order;
- missing, unknown, duplicated, and reordered columns;
- rejection of non-UTF-8 contract data;
- `Asia/Shanghai` parsing, UTC conversion, and minute precision;
- thousands-separated two-decimal money and invalid scale/value cases;
- `成功`, `失败`, blank, and unknown statuses;
- empty trace-number quarantine;
- exact duplicates and same-key conflicts;
- institution/date mismatch and multiple-date input;
- parsed rows unequal to CLI `totalRows`;
- deterministic replay and candidate identity;
- multiple currencies without aggregation;
- prohibited PAN detection;
- redaction of identifiers, sensitive fields, rows, and paths.

Round 1A acceptance requires:

- no SmartBI request and no MySQL connection;
- all new production behavior developed test-first;
- all existing tests remain green;
- new unit, contract, and replay tests pass;
- Ruff format/lint, strict mypy, secret scan, and `git diff --check` pass;
- no real CSV or real transaction value enters source control or test output;
- the result is a stable persistence input for Round 1B.

## 10. Compatibility, migration, and rollback

Round 1A adds offline modules and synthetic fixtures only. It changes no external API, database,
production data, or report page. The sample HTML remains a presentation target and does not become
a data source.

Schema and rule changes use new explicit versions. Rolling back Round 1A code does not delete or
modify accepted RAW packages and does not reverse ADR-0001. No database rollback is required
because Round 1A introduces no migration or connection.

Round 1B will persist the accepted design into MySQL 8.4 through reviewed Alembic migrations and
real integration tests. Round 2 will implement the managed SmartBI adapter and source-encoding
boundary. Neither later round may weaken the contracts defined here without an approved versioned
change.
