"""Reusable sparse DWS from immutable DWD values; all formulas are delegated.

One base grain contains all FactDimensions. Comparison cells are retained for
reuse; totals cover only the current window. Named rollups must reference these
cells and may not be included alongside them in additive metric evaluation.
No source quality is inferred here: callers separately use input evidence.
"""

from dataclasses import dataclass, fields, replace
from hashlib import sha256

from cardbi.contracts.report_facts import DwdFact, DwdResult, FactDimensions
from cardbi.contracts.report_input import SafeCode, _canonical, _reject, _text, _wire
from cardbi.contracts.report_metrics import CardGroupCell, DwsResult, ReportRequest
from cardbi.metrics.calculations import (
    MONEY_METRIC_IDS,
    aggregate_fact_cell,
    evaluate_card_groups,
    evaluate_metric,
    evaluate_money,
    evaluate_response_coverage,
)
from cardbi.metrics.definitions import METRIC_DEFINITIONS_V1


@dataclass(frozen=True, slots=True)
class CompositeMerchantSelection:
    """Exact institution/MID pairs. None at the API means all; empty means none.

    Keys are conformed dimension IDs, including opaque strings and leading zeros.
    An unknown or blank MID is an absence bucket, never a selected merchant.
    """

    keys: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        if type(self.keys) is not tuple:
            _reject(SafeCode.MUTABLE_VALUE)
        for pair in self.keys:
            if type(pair) is not tuple or len(pair) != 2:
                _reject()
            _text(pair[0], 128)
            _text(pair[1])
            if not pair[1].strip() or pair[1] == "unknown":
                _reject(SafeCode.UNKNOWN_DIMENSION)
        object.__setattr__(self, "keys", tuple(sorted(set(self.keys))))


def merchant_pair_sha256(institution_id: str, merchant_id: str) -> str:
    """Domain-separated pair identity for an immutable selection dependency."""
    pair = CompositeMerchantSelection(((institution_id, merchant_id),)).keys[0]
    return sha256(_canonical({"domain": "cardbi.composite-merchant.v1", "key": pair})).hexdigest()


def cell_identity(dimensions: FactDimensions) -> str:
    """A digest identifies dimensions only; it is neither a fact nor subject ID."""
    if not isinstance(dimensions, FactDimensions):
        _reject()
    dimensions.__post_init__()
    return sha256(
        _canonical({"domain": "cardbi.dws-cell.v1", "dimensions": _wire(dimensions)})
    ).hexdigest()


def _dimension_key(dimensions: FactDimensions) -> tuple[str | int, ...]:
    return (
        dimensions.business_date.isoformat(),
        dimensions.source_hour,
        dimensions.institution_id,
        dimensions.payment_channel_id,
        dimensions.owning_channel_id,
        dimensions.merchant_id,
        dimensions.currency,
        dimensions.transaction_type,
        dimensions.card_type,
        dimensions.bin6,
        dimensions.three_ds_tag,
        dimensions.payment_type_id,
        dimensions.response_code,
    )


def _selected(fact: DwdFact, request: ReportRequest) -> bool:
    dims = fact.dimensions
    in_current = request.window.start <= dims.business_date <= request.window.end
    comparison = request.comparison_window
    in_comparison = (
        comparison is not None and comparison.start <= dims.business_date <= comparison.end
    )
    if not (in_current or in_comparison):
        return False
    return all(
        not allowed or getattr(dims, dimension) in allowed
        for dimension, allowed in (
            ("institution_id", request.filters.institution_ids),
            ("payment_channel_id", request.filters.payment_channel_ids),
            ("owning_channel_id", request.filters.owning_channel_ids),
            ("merchant_id", request.filters.merchant_ids),
            ("currency", request.filters.currencies),
            ("transaction_type", request.filters.transaction_types),
            ("card_type", request.filters.card_types),
            ("three_ds_tag", request.filters.three_ds_tags),
            ("payment_type_id", request.filters.payment_type_ids),
        )
    )


def _dwd_digest(dwd: DwdResult) -> str:
    # Canonical ordering is part of S0's authored DWD stage digest contract.
    facts = tuple(
        sorted(
            (
                replace(
                    fact,
                    lineage=tuple(
                        sorted(
                            fact.lineage,
                            key=lambda item: (item.input_version_id, item.row_version_id),
                        )
                    ),
                )
                for fact in dwd.facts
            ),
            key=lambda item: item.record.row_version_id,
        )
    )
    ordered = replace(dwd, facts=facts)
    payload = {
        field.name: _wire(getattr(ordered, field.name))
        for field in fields(ordered)
        if field.name != "facts_sha256"
    }
    return sha256(_canonical({"domain": "cardbi.report-dwd.v1", "result": payload})).hexdigest()


def aggregate_dws(
    dwd: DwdResult,
    request: ReportRequest,
    *,
    merchant_selection: CompositeMerchantSelection | None = None,
) -> DwsResult:
    if not isinstance(dwd, DwdResult) or not isinstance(request, ReportRequest):
        _reject()
    dwd.__post_init__()
    request.__post_init__()
    if merchant_selection is not None:
        if not isinstance(merchant_selection, CompositeMerchantSelection):
            _reject()
        merchant_selection.__post_init__()
    if _dwd_digest(dwd) != dwd.facts_sha256:
        _reject(SafeCode.DIGEST_MISMATCH)
    if len({fact.record.source_resource_id for fact in dwd.facts}) > 1:
        _reject(SafeCode.INPUT_MISMATCH)
    by_dimensions: dict[FactDimensions, list[DwdFact]] = {}
    by_group: dict[tuple[str, FactDimensions], list[DwdFact]] = {}
    pairs = set(merchant_selection.keys) if merchant_selection is not None else None
    selected = tuple(
        fact
        for fact in dwd.facts
        if _selected(fact, request)
        and (
            pairs is None or (fact.dimensions.institution_id, fact.dimensions.merchant_id) in pairs
        )
    )
    for fact in selected:
        by_dimensions.setdefault(fact.dimensions, []).append(fact)
        group = fact.record.masked_card_group or "unknown"
        by_group.setdefault((group, fact.dimensions), []).append(fact)
    cells = tuple(
        aggregate_fact_cell(dimensions, tuple(by_dimensions[dimensions]))
        for dimensions in sorted(by_dimensions, key=_dimension_key)
    )
    groups = tuple(
        CardGroupCell(group, aggregate_fact_cell(dimensions, tuple(by_group[group, dimensions])))
        for group, dimensions in sorted(by_group, key=lambda key: (key[0], _dimension_key(key[1])))
    )
    current = tuple(
        cell
        for cell in cells
        if request.window.start <= cell.dimensions.business_date <= request.window.end
    )
    current_groups = tuple(
        group
        for group in groups
        if request.window.start <= group.cell.dimensions.business_date <= request.window.end
    )
    current_facts = tuple(
        fact
        for fact in selected
        if request.window.start <= fact.dimensions.business_date <= request.window.end
    )
    totals = [
        evaluate_metric(definition.metric_id, current)
        for definition in METRIC_DEFINITIONS_V1
        if definition.metric_id not in MONEY_METRIC_IDS
        and definition.metric_id
        not in ("response.description_coverage", "card_group.observed_count")
    ]
    currencies = sorted(
        {cell.dimensions.currency for cell in current} | set(request.filters.currencies)
    )
    for metric_id in MONEY_METRIC_IDS:
        if not currencies:
            totals.append(evaluate_metric(metric_id, ()))
        for currency in currencies:
            totals.append(
                evaluate_money(
                    metric_id,
                    tuple(cell for cell in current if cell.dimensions.currency == currency),
                    currency,
                )
            )
    totals.extend((evaluate_response_coverage(current_facts), evaluate_card_groups(current_groups)))
    result = DwsResult(
        cells,
        groups,
        tuple(
            sorted(
                totals, key=lambda metric: (metric.metric_id, metric.version, metric.currency or "")
            )
        ),
        "0" * 64,
    )
    payload = {
        field.name: _wire(getattr(result, field.name))
        for field in fields(result)
        if field.name != "dws_sha256"
    }
    return replace(
        result,
        dws_sha256=sha256(
            _canonical({"domain": "cardbi.report-dws.v1", "result": payload})
        ).hexdigest(),
    )
