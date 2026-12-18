"""The sole executable metric/formula implementation.

Cells are the sparse additive base grain, never precomputed report rollups.
Rates divide merged integer components in an explicit deterministic context.
Money remains exact DECIMAL(65,2), including under a hostile ambient context.
This module returns observed values; coverage/qualification are separate gates.
"""

from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext

from cardbi.contracts.report_facts import (
    DwdFact,
    FactDimensions,
    FixedInputBundle,
    TransactionKind,
)
from cardbi.contracts.report_input import (
    CapabilityState,
    SafeCode,
    _count,
    _currency,
    _money,
    _reject,
    _tuple_of,
)
from cardbi.contracts.report_metrics import CardGroupCell, DwsCell, MetricValue
from cardbi.contracts.report_additive import AdditiveTotals
from cardbi.contracts.report_partition import AdditiveCountPartition
from cardbi.metrics.definitions import METRIC_DEFINITIONS_V1

_DEFINITIONS = {item.metric_id: item for item in METRIC_DEFINITIONS_V1}
MONEY_METRIC_IDS = ("consumption.attempt_amount", "consumption.success_amount")
CONSUMPTION_TYPE = "消费"


def _definition(metric_id: str) -> None:
    if type(metric_id) is not str or metric_id not in _DEFINITIONS:
        _reject()


def unavailable(
    metric_id: str, reason: SafeCode = SafeCode.MISSING_EVIDENCE, *, currency: str | None = None
) -> MetricValue:
    _definition(metric_id)
    return MetricValue(
        metric_id, "v1", None, None, None, currency, CapabilityState.UNAVAILABLE, (reason.value,)
    )


def _count_value(metric_id: str, number: int) -> MetricValue:
    _count(number)
    return MetricValue(metric_id, "v1", number, None, number, None, CapabilityState.AVAILABLE, ())


def _ratio(
    metric_id: str, numerator: int, denominator: int, *, reasons: tuple[str, ...] = ()
) -> MetricValue:
    _count(numerator)
    _count(denominator)
    if numerator > denominator:
        _reject(SafeCode.RECONCILIATION_FAILED)
    if denominator == 0:
        return MetricValue(
            metric_id,
            "v1",
            numerator,
            denominator,
            None,
            None,
            CapabilityState.UNAVAILABLE,
            (SafeCode.ZERO_DENOMINATOR.value,),
        )
    with localcontext(Context(prec=80, rounding=ROUND_HALF_EVEN)):
        value = Decimal(numerator) / Decimal(denominator)
    return MetricValue(
        metric_id,
        "v1",
        numerator,
        denominator,
        value,
        None,
        CapabilityState.DEGRADED if reasons else CapabilityState.AVAILABLE,
        reasons,
    )


def sum_money(amounts: tuple[Decimal, ...]) -> Decimal:
    """Exact addition before the final persistence-range check; no truncation."""
    _tuple_of(amounts, Decimal)
    for amount in amounts:
        _money(amount)
    # Each coefficient fits 65 digits. n terms need at most ceil(log10(n))
    # extra digits; constructing a fresh Context avoids inherited rounding/traps.
    with localcontext(Context(prec=67 + len(str(len(amounts))), rounding=ROUND_HALF_EVEN)):
        total = sum(amounts, Decimal("0.00"))
    _money(total)
    # Validation above rejects nonzero excess scale before quantization; this
    # only fixes the representation of an already exact two-place amount.
    if not total:
        return Decimal("0.00")
    with localcontext(Context(prec=65, rounding=ROUND_HALF_EVEN)):
        return total.quantize(Decimal("0.01"))


def _cells(cells: tuple[DwsCell, ...]) -> None:
    _tuple_of(cells, DwsCell)
    for cell in cells:
        cell.__post_init__()
    if len({cell.dimensions for cell in cells}) != len(cells):
        _reject(SafeCode.RECONCILIATION_FAILED)


def _consumption(cells: tuple[DwsCell, ...]) -> tuple[DwsCell, ...]:
    return tuple(cell for cell in cells if cell.dimensions.transaction_type == CONSUMPTION_TYPE)


def _terminal(cells: tuple[DwsCell, ...]) -> int:
    total = sum(cell.success_count + cell.failed_count for cell in _consumption(cells))
    _count(total)
    return total


def evaluate_money(metric_id: str, cells: tuple[DwsCell, ...], currency: str) -> MetricValue:
    """Explicit currency permits an exact zero for an empty *observed* scope.

    The report capability gate must independently prove complete zero coverage.
    This helper never chooses a currency or applies an FX conversion.
    """
    if metric_id not in MONEY_METRIC_IDS:
        _reject()
    _currency(currency)
    _cells(cells)
    if any(cell.dimensions.currency != currency for cell in cells):
        _reject()
    return _money_value(metric_id, _consumption(cells), currency)


def _money_value(metric_id: str, eligible: tuple[DwsCell, ...], currency: str) -> MetricValue:
    """Private formula over a population validated by this module's entry point."""
    field = "attempt_amount" if metric_id == "consumption.attempt_amount" else "success_amount"
    total = sum_money(tuple(getattr(cell, field) for cell in eligible))
    return _money_total_value(metric_id, total, currency)


def _money_total_value(metric_id: str, total: Decimal, currency: str) -> MetricValue:
    """One range/representation/output finalizer for cell and additive entries."""
    total = sum_money((total,))
    return MetricValue(metric_id, "v1", total, None, total, currency, CapabilityState.AVAILABLE, ())


def evaluate_metric(metric_id: str, cells: tuple[DwsCell, ...]) -> MetricValue:
    """Evaluate an additive base population; refuse invented missing evidence.

    source.* needs FixedInputBundle, dimension.share needs a separately bound
    base population, response coverage needs facts, card groups need protected
    CardGroupCells. None of these can be reconstructed from ordinary cells.
    """
    return evaluate_metrics(cells, ((metric_id, None),))[0]


def _count_metric(metric_id: str, success: int, failed: int) -> MetricValue:
    """The same v1 integer/rate formulas, shared by scalar and batch evaluation."""
    terminal = success + failed
    for number in (success, failed, terminal):
        _count(number)
    if metric_id == "consumption.terminal_count":
        return _count_value(metric_id, terminal)
    if metric_id == "consumption.success_count":
        return _count_value(metric_id, success)
    if metric_id == "consumption.failed_count":
        return _count_value(metric_id, failed)
    if metric_id == "consumption.terminal_success_rate":
        return _ratio(metric_id, success, terminal)
    if metric_id == "consumption.failed_rate":
        return _ratio(metric_id, failed, terminal)
    return unavailable(metric_id)


def evaluate_metrics(
    cells: tuple[DwsCell, ...], requests: tuple[tuple[str, str | None], ...]
) -> tuple[MetricValue, ...]:
    """Validate one exact immutable population once, then evaluate requested metrics.

    No reusable validation token/boolean/checksum is accepted from callers. The
    structural check and private formula calls are in this one synchronous call.
    Explicit money requests select their own source currency from the population;
    a money request without currency retains scalar empty/mixed-currency rules.
    """
    _tuple_of(requests, tuple)
    for request in requests:
        if len(request) != 2:
            _reject()
        metric_id, currency = request
        _definition(metric_id)
        if currency is not None:
            _currency(currency)
            if metric_id not in MONEY_METRIC_IDS:
                _reject()
    _cells(cells)
    eligible = _consumption(cells)
    need_counts = any(metric_id not in MONEY_METRIC_IDS for metric_id, _ in requests)
    success = sum(cell.success_count for cell in eligible) if need_counts else 0
    failed = sum(cell.failed_count for cell in eligible) if need_counts else 0
    amounts: dict[str, tuple[DwsCell, ...]] = {}
    results = []
    for metric_id, currency in requests:
        if metric_id not in MONEY_METRIC_IDS:
            results.append(_count_metric(metric_id, success, failed))
            continue
        if currency is None:
            currencies = {cell.dimensions.currency for cell in cells}
            if not currencies:
                results.append(unavailable(metric_id))
                continue
            if len(currencies) != 1:
                _reject()
            currency = next(iter(currencies))
        if currency not in amounts:
            amounts[currency] = tuple(c for c in eligible if c.dimensions.currency == currency)
        results.append(_money_value(metric_id, amounts[currency], currency))
    return tuple(results)


def evaluate_additive(
    totals: AdditiveTotals, requests: tuple[tuple[str, str | None], ...]
) -> tuple[MetricValue, ...]:
    """Evaluate requested eligible sums; no cells, I/O, coverage or authority.

    This preparatory entry mirrors evaluate_metrics, including unsupported
    definitions returning unavailable. In particular dimension.share needs the
    separate exact-subset entry and cannot be inferred from a pair of totals.
    Unused aggregate components are never range-checked as requested metrics.
    """
    _tuple_of(requests, tuple)
    for request in requests:
        if len(request) != 2:
            _reject()
        metric_id, currency = request
        _definition(metric_id)
        if currency is not None:
            _currency(currency)
            if metric_id not in MONEY_METRIC_IDS:
                _reject()
    if type(totals) is not AdditiveTotals:
        _reject()
    totals.__post_init__()  # No reusable validation certificate/cache.
    amounts = {item.currency: item for item in totals.money}
    results: list[MetricValue] = []
    for metric_id, currency in requests:
        if metric_id not in MONEY_METRIC_IDS:
            success, failed = totals.success_count, totals.failed_count
            if success is None or failed is None:
                _reject(SafeCode.MISSING_EVIDENCE)
            results.append(_count_metric(metric_id, success, failed))
            continue
        if currency is None:
            if not totals.observed_currencies:
                results.append(unavailable(metric_id))
                continue
            if len(totals.observed_currencies) != 1:
                _reject()
            currency = totals.observed_currencies[0]
        if currency not in totals.observed_currencies:
            total = Decimal("0.00")  # Explicit absent currency selects an empty population.
        else:
            item = amounts.get(currency)
            if item is None:
                _reject(SafeCode.MISSING_EVIDENCE)
            value = (
                item.attempt_amount
                if metric_id == "consumption.attempt_amount"
                else item.success_amount
            )
            if value is None:
                _reject(SafeCode.MISSING_EVIDENCE)
            total = value
        results.append(_money_total_value(metric_id, total, currency))
    return tuple(results)


def evaluate_dimension_share(
    selected: tuple[DwsCell, ...], base: tuple[DwsCell, ...]
) -> MetricValue:
    """Count share of an exact subset of the same additive base cells."""
    _cells(selected)
    _cells(base)
    by_dimensions = {cell.dimensions: cell for cell in base}
    if any(by_dimensions.get(cell.dimensions) != cell for cell in selected):
        _reject(SafeCode.RECONCILIATION_FAILED)
    return _ratio("dimension.share", _terminal(selected), _terminal(base))


def evaluate_partition_shares(partition: AdditiveCountPartition) -> tuple[MetricValue, ...]:
    """Pure complete CARD_TYPE partition arithmetic; no membership/authority proof.

    Real per-grain validity, exact subset/presence and bound population evidence
    remain the future trusted producer's responsibility. No consumer is wired.
    """
    if type(partition) is not AdditiveCountPartition:
        _reject()
    partition.__post_init__()  # Recheck nested values; no reusable validation flag.
    denominator = partition.base_success_count + partition.base_failed_count
    return tuple(
        _ratio("dimension.share", part.success_count + part.failed_count, denominator)
        for part in partition.parts
    )


def evaluate_input_quality(bundle: FixedInputBundle) -> tuple[MetricValue, ...]:
    """Evidence counts only: no transaction-cell, member or raw-CSV inference."""
    if not isinstance(bundle, FixedInputBundle):
        _reject()
    bundle.__post_init__()
    metrics = tuple(
        _count_value("source." + field, sum(getattr(item, field) for item in bundle.evidence))
        for field in (
            "raw_count",
            "parsed_count",
            "accepted_count",
            "conflict_count",
            "quarantined_count",
        )
    )
    duplicate = sum(item.duplicate_count for item in bundle.evidence)
    parsed = sum(item.parsed_count for item in bundle.evidence)
    reasons = (
        ()
        if all(item.complete for item in bundle.evidence)
        else (SafeCode.OBSERVATION_INCOMPLETE.value,)
    )
    return metrics + (
        _ratio("source.duplicate_ratio", duplicate, parsed, reasons=reasons),
        unavailable("source.field_completeness"),
    )


def _facts(facts: tuple[DwdFact, ...]) -> None:
    _tuple_of(facts, DwdFact)
    for fact in facts:
        fact.__post_init__()
        if (fact.kind is TransactionKind.CONSUMPTION) != (
            fact.dimensions.transaction_type == CONSUMPTION_TYPE
        ):
            _reject()
    if len({fact.record.row_version_id for fact in facts}) != len(facts) or len(
        {fact.record.candidate_key_digest for fact in facts}
    ) != len(facts):
        _reject(SafeCode.CONFLICTING_VERSION)


def aggregate_fact_cell(dimensions: FactDimensions, facts: tuple[DwdFact, ...]) -> DwsCell:
    """Sufficient statistics for one grain, including separate nonconsumption cells."""
    _facts(facts)
    if not facts or any(fact.dimensions != dimensions for fact in facts):
        _reject(SafeCode.RECONCILIATION_FAILED)
    successful = tuple(fact for fact in facts if fact.record.status.value == "成功")
    failed = tuple(fact for fact in facts if fact.record.status.value == "失败")
    if len(successful) + len(failed) != len(facts):
        _reject()
    return DwsCell(
        dimensions,
        len(successful),
        len(failed),
        sum_money(tuple(fact.record.amount for fact in facts)),
        sum_money(tuple(fact.record.amount for fact in successful)),
    )


def evaluate_response_coverage(facts: tuple[DwdFact, ...]) -> MetricValue:
    """Known nonblank raw descriptions among terminal consumption facts."""
    _facts(facts)
    eligible = tuple(fact for fact in facts if fact.kind is TransactionKind.CONSUMPTION)
    present = sum(
        bool(fact.record.payment_response_description.strip())
        and fact.record.payment_response_description.strip() != "unknown"
        for fact in eligible
    )
    return _ratio("response.description_coverage", present, len(eligible))


def evaluate_card_groups(groups: tuple[CardGroupCell, ...]) -> MetricValue:
    """Controlled observed masked-group union, never a physical-card count.

    An unknown placeholder contributes no known key and makes the scope partial.
    Known groups still carry the collision/hand-masking limitation. Values must
    not be exposed together with protected group keys in leadership models.
    """
    _tuple_of(groups, CardGroupCell)
    for group in groups:
        group.__post_init__()
    if len({(group.masked_card_group, group.cell.dimensions) for group in groups}) != len(groups):
        _reject(SafeCode.RECONCILIATION_FAILED)
    eligible = tuple(
        group
        for group in groups
        if group.cell.dimensions.transaction_type == CONSUMPTION_TYPE
        and group.cell.success_count + group.cell.failed_count > 0
    )
    keys = {group.masked_card_group for group in eligible if group.masked_card_group != "unknown"}
    count = len(keys)
    _count(count)
    return MetricValue(
        "card_group.observed_count",
        "v1",
        count,
        None,
        count,
        None,
        CapabilityState.DEGRADED if eligible else CapabilityState.AVAILABLE,
        (SafeCode.OBSERVATION_INCOMPLETE.value,) if eligible else (),
    )
