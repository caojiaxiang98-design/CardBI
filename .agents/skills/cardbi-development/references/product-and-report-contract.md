# CardBI Product and Report Contract

## Product objective

CardBI is an internal acquiring analytics platform for leadership, business, operations, and data users. It converts SmartBI CLI batch exports into traceable dashboards and reports while retaining the eight-chapter information architecture of the MPGS sample HTML.

The product is T+1 batch analytics. It does not make real-time payment decisions or execute blocking/routing actions.

## Current verified boundary

- Verified institutions: SwiftPass(HongKong) and AUB.
- Verified full-day date: 2026-08-01.
- Primary verified transaction view: `刷卡交易订单2`.
- MPGS HTML: visual and analytical reference only; MPGS data coverage is not implied.
- Chargeback and fraud views: metadata discovered, actual event coverage and linkage not yet proven.

Do not turn these observations into universal truths. New institutions, dates, or views require P0 validation.

## Product pages

1. **Operations overview** — terminal consumption KPIs, per-currency amounts, institution/channel/merchant rankings, card brand, 3DS tag, response-code distribution, and data quality.
2. **Dynamic eight-chapter report** — retains the target HTML navigation and explicitly shows each module's capability state.
3. **Transaction and behavior observation** — controlled paginated detail and masked-card-group observations; no automatic blocking.
4. **Data and report center** — batches, coverage, raw/deduplicated counts, conflicts, completeness, failures, and HTML/PDF archives.

Wallet, issuer/BIN, precise card behavior, chargeback/fraud linkage, unified FX, and full 3DS-process analysis are conditional modules.

## Capability states

Every report module and API response must distinguish:

| State | Meaning | UI behavior |
|---|---|---|
| `available` | Required source and quality checks passed | Show calculated data and provenance |
| `degraded` | A defined partial or substitute contract is used | Show result plus limitation and missing requirement |
| `unavailable` | Required evidence is absent or unverified | Show reason and required data; no number |
| `zero` | Complete validated scope produced a genuine zero | Show `0` with coverage metadata |

Do not implement fallback business values. Test fixtures and story/demo data must be isolated from production paths and visibly marked outside production reports.

## Eight-chapter contract

| Target chapter | Current first-release contract | Required upgrade |
|---|---|---|
| 1. Overall summary | Deduplicated terminal consumption, success/failure, terminal success rate, per-currency amount | Full lifecycle and verified chargeback/fraud KPIs |
| 1.1 Daily trend | Opens after continuous daily coverage; one day is an observation, not a trend | Complete comparison period and late-data rules |
| 1.2 Card group × payment | Visa/MC × raw verified payment type | Explicit wallet entry and reliable card-product mapping |
| 2. Historical comparison | Opens after aligned current/base-period backfill | Wallet/MADA history for exact sample decomposition |
| 2.2 Fraud-card trace | Unavailable | Verified fraud events, transaction key, stable card token, observation cutoff |
| 2.3 Chargeback | Conditional independent event analysis first | Case key, original transaction key, cohort definition, delay model |
| 2.4 Business shape | Descriptive structural comparison only | Business/product context and stable identity; never claim proof of legitimacy |
| 3. Card groups | Visa/MC only | Versioned BIN/card-product mapping for MADA and other products |
| 3.1 3DS | on/non tag statistics | Authentication-stage, ECI, challenge, exemption, outcome data |
| 3.2 Wallet | Unavailable | Explicit Apple Pay/Google Pay/other wallet field and coverage test |
| 4. Merchant | Core KPIs available; observed first date only | MCC, location, actual activation date, merchant-group master data |
| 4.2 BIN country | BIN6 ranking may be shown only as BIN6 | Versioned BIN6/BIN8 country/issuer/network mapping and match rate |
| 4.3/4.4 Card behavior | Masked-card-group observations; `needs_review` wording | Stable irreversible cross-channel card token for precise behavior |
| 5. Issuer | Unavailable | Issuer/country field or approved BIN mapping with unknown bucket |
| 6. Failure | Raw code TopN and confirmed mappings | Channel/version-specific error dictionaries plus 3DS/risk detail |
| 7. Time/amount | Source-time hourly and per-currency buckets | Confirmed source timezone; dated FX for unified currency |
| 8. Conclusions | Evidence-linked facts and review hypotheses only | Conditional topics open only when their data contracts pass |

## Report consistency

- Dashboard, eight-chapter HTML, PDF, and CSV consume the same report/metric view models and snapshot ID.
- Each artifact displays coverage dates, institutions, currencies, last update, batch/snapshot, and metric-version information.
- HTML/PDF presentation may differ for pagination, but business values and availability states must match exactly.
- Automated conclusions cite metric IDs, values, comparison period, dimensions, and limitations.
- Never present causality, user intent, fraud proof, “zero false positives,” or projected improvement without separately approved evidence.

## Architecture changes

A change to source mode, storage engine, service boundaries, real-time behavior, metric semantics, or security model requires a short ADR containing context, decision, alternatives, migration, rollback, and impacted contracts. A feature request alone does not authorize architecture drift.

