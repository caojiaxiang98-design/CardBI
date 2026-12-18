"""Pure old/new metric parity; genuine cells exist only in this test oracle."""

from dataclasses import replace
from decimal import Context, Decimal, Inexact, Rounded, localcontext
from importlib import import_module

import pytest

from cardbi.contracts.report_input import SnapshotContractError, _canonical, _wire
from cardbi.metrics.calculations import CONSUMPTION_TYPE, evaluate_metrics
from tests.unit.metrics.test_calculations import cell


def api():
    calculations = import_module("cardbi.metrics.calculations")
    assert hasattr(calculations, "evaluate_additive"), "pure additive metric entry is missing"
    contracts = import_module("cardbi.contracts.report_additive")
    return contracts, calculations.evaluate_additive


def totals(cells, requests):
    """Independent exact coefficient/integer oracle, not production aggregation."""
    contracts, _ = api()
    eligible = tuple(c for c in cells if c.dimensions.transaction_type == CONSUMPTION_TYPE)
    observed = tuple(sorted({c.dimensions.currency for c in cells}))
    fields = {}
    for metric, currency in requests:
        if metric not in ("consumption.attempt_amount", "consumption.success_amount"):
            continue
        if currency is None:
            if len(observed) != 1:
                continue
            currency = observed[0]
        if currency in observed:
            fields.setdefault(currency, set()).add(
                "attempt_amount" if metric.endswith("attempt_amount") else "success_amount"
            )

    def exact(values):
        cents = []
        for value in values:
            sign, digits, exponent = value.as_tuple()
            coefficient = int("".join(str(d) for d in digits)) * (-1 if sign else 1)
            power = int(exponent) + 2
            assert power >= 0 or coefficient % 10 ** (-power) == 0
            cents.append(coefficient * 10**power if power >= 0 else coefficient // 10 ** (-power))
        total = sum(cents)
        return Decimal((int(total < 0), tuple(map(int, str(abs(total)))), -2))

    money = tuple(
        contracts.AdditiveMoneyTotals(
            currency,
            **{
                name: exact(getattr(c, name) for c in eligible if c.dimensions.currency == currency)
                for name in fields[currency]
            },
        )
        for currency in sorted(fields)
    )
    need_counts = any(
        not m.startswith("consumption.") or not m.endswith("amount") for m, _ in requests
    )
    return contracts.AdditiveTotals(
        observed,
        sum(c.success_count for c in eligible) if need_counts else None,
        sum(c.failed_count for c in eligible) if need_counts else None,
        money,
    )


def same(cells, requests):
    _, entry = api()
    expected = evaluate_metrics(cells, requests)
    result = entry(totals(cells, requests), requests)
    assert result == expected
    assert _canonical(_wire(result)) == _canonical(_wire(expected))
    return result


COUNTS = (
    "consumption.terminal_count",
    "consumption.success_count",
    "consumption.failed_count",
    "consumption.terminal_success_rate",
    "consumption.failed_rate",
)


@pytest.mark.parametrize("empty", [False, True])
def test_count_money_order_duplicates_and_bytes(empty):
    cells = (
        ()
        if empty
        else (
            replace(cell(1, 2), attempt_amount=Decimal("0.30"), success_amount=Decimal("0.10")),
            replace(cell(2, 1, merchant_id="other"), attempt_amount=Decimal("0.71")),
            replace(cell(99, 1, transaction_type="退货"), attempt_amount=Decimal("999.00")),
        )
    )
    requests = tuple((m, None) for m in COUNTS) + (
        ("consumption.success_amount", "PHP"),
        ("consumption.attempt_amount", None),
        (COUNTS[3], None),
        ("source.raw_count", None),
        ("dimension.share", None),
    )
    same(cells, requests)


def test_multicurrency_explicit_absent_currency_and_nonconsumption_known_domain():
    cells = (
        replace(cell(1, 2), attempt_amount=Decimal("3.00"), success_amount=Decimal("1.00")),
        replace(cell(9, 9, currency="USD"), attempt_amount=Decimal("8.00")),
        cell(7, 8, currency="EUR", transaction_type="退货"),
    )
    requests = tuple(("consumption.success_amount", c) for c in ("USD", "PHP", "EUR", "JPY"))
    same(cells, requests)
    _, entry = api()
    request = (("consumption.attempt_amount", None),)
    with pytest.raises(SnapshotContractError) as old:
        evaluate_metrics(cells, request)
    with pytest.raises(SnapshotContractError) as new:
        entry(totals(cells, request), request)
    assert old.value.code == new.value.code


def test_hostile_decimal_context_and_exact_boundary():
    cells = (
        replace(cell(1, 2), attempt_amount=Decimal("9" * 63 + ".98")),
        replace(cell(2, 0, merchant_id="penny"), attempt_amount=Decimal("0.01")),
    )
    requests = (("consumption.attempt_amount", "PHP"), (COUNTS[3], None))
    with localcontext(Context(prec=2, traps=[Inexact, Rounded])):
        result = same(cells, requests)
    assert result[0].value == Decimal("9" * 63 + ".99")


@pytest.mark.parametrize("amount", [Decimal("-0.000"), Decimal("1.0000"), Decimal("-1.20")])
def test_exact_existing_money_representation_is_preserved(amount):
    same((replace(cell(0, 0), success_amount=amount),), (("consumption.success_amount", None),))


def test_unrequested_overflowing_components_do_not_reject_valid_requests():
    maximum = Decimal("9" * 63 + ".99")
    cells = (
        replace(cell(1, 0), attempt_amount=Decimal("0.01")),
        replace(cell(2**64 - 1, 0, currency="USD"), attempt_amount=maximum),
        replace(cell(1, 0, merchant_id="other", currency="USD"), attempt_amount=maximum),
    )
    same(cells, (("consumption.attempt_amount", "PHP"),))
    nonconsumption = tuple(
        replace(c, dimensions=replace(c.dimensions, transaction_type="退货")) for c in cells
    )
    same(nonconsumption, ((COUNTS[0], None), ("consumption.attempt_amount", "USD")))
    contracts, entry = api()
    # Unused aggregate values may exceed final metric limits, unlike per-grain cells.
    supplied = contracts.AdditiveTotals(
        ("PHP", "USD"),
        2**64,
        0,
        (
            contracts.AdditiveMoneyTotals("PHP", Decimal("0.01")),
            contracts.AdditiveMoneyTotals("USD", Decimal("1" + "0" * 64)),
        ),
    )
    assert entry(supplied, (("consumption.attempt_amount", "PHP"),)) == evaluate_metrics(
        cells, (("consumption.attempt_amount", "PHP"),)
    )


@pytest.mark.parametrize("kind", ["success", "failed", "terminal", "money"])
def test_requested_overflow_matches_old_error(kind):
    maximum = Decimal("9" * 63 + ".99")
    cells = (cell(2**64 - 1, 0), cell(1, 0, merchant_id="other"))
    request = ((COUNTS[0], None),)
    if kind == "failed":
        cells = (cell(0, 2**64 - 1), cell(0, 1, merchant_id="other"))
    elif kind == "terminal":
        cells = (cell(2**64 - 1, 0), cell(0, 1, merchant_id="other"))
    elif kind == "money":
        cells = tuple(replace(c, attempt_amount=maximum) for c in cells)
        request = (("consumption.attempt_amount", "PHP"),)
    _, entry = api()
    with pytest.raises(SnapshotContractError) as old:
        evaluate_metrics(cells, request)
    with pytest.raises(SnapshotContractError) as new:
        entry(totals(cells, request), request)
    assert old.value.code == new.value.code


def test_request_order_controls_error_precedence():
    cells = tuple(
        replace(c, attempt_amount=Decimal("9" * 63 + ".99"))
        for c in (cell(2**64 - 1, 0), cell(1, 0, merchant_id="other"))
    )
    _, entry = api()
    for requests in (
        (("consumption.attempt_amount", "PHP"), (COUNTS[0], None)),
        ((COUNTS[0], None), ("consumption.attempt_amount", "PHP")),
    ):
        with pytest.raises(SnapshotContractError) as old:
            evaluate_metrics(cells, requests)
        with pytest.raises(SnapshotContractError) as new:
            entry(totals(cells, requests), requests)
        assert new.value.code == old.value.code


def test_missing_components_and_mutated_contract_are_revalidated():
    contracts, entry = api()
    value = contracts.AdditiveTotals(("PHP",))
    for request in (((COUNTS[0], None),), (("consumption.success_amount", None),)):
        with pytest.raises(SnapshotContractError, match="MISSING_EVIDENCE"):
            entry(value, request)
    object.__setattr__(value, "observed_currencies", ("PHP", "PHP"))
    with pytest.raises(SnapshotContractError):
        entry(value, ())


@pytest.mark.parametrize("bad", [True, -1, 0.1, "1"])
def test_count_component_exact_primitive_contract(bad):
    contracts, _ = api()
    with pytest.raises(SnapshotContractError):
        contracts.AdditiveTotals(("PHP",), bad, 0)


@pytest.mark.parametrize("bad", [0.1, "1.00", Decimal("NaN"), Decimal("Infinity")])
def test_money_component_exact_finite_contract(bad):
    contracts, _ = api()
    with pytest.raises(SnapshotContractError):
        contracts.AdditiveMoneyTotals("PHP", bad)


@pytest.mark.parametrize(
    "requests", [[], (("invented", None),), ((COUNTS[0], "USD"),), ((COUNTS[0],),)]
)
def test_invalid_requests_match_existing_rejection(requests):
    contracts, entry = api()
    with pytest.raises(SnapshotContractError) as old:
        evaluate_metrics((), requests)
    with pytest.raises(SnapshotContractError) as new:
        entry(contracts.AdditiveTotals(()), requests)
    assert new.value.code == old.value.code


def test_empty_requests_and_all_defined_unsupported_requests():
    from cardbi.metrics.definitions import METRIC_DEFINITIONS_V1

    same((), ())
    same(
        (cell(2, 3),),
        tuple(
            (d.metric_id, None) for d in METRIC_DEFINITIONS_V1 if not d.metric_id.endswith("amount")
        ),
    )


@pytest.mark.parametrize("bad", [(), ["PHP"], ("USD", "PHP"), ("PHP", "PHP"), ("php",)])
def test_observed_currency_shape_and_empty_inconsistency(bad):
    contracts, _ = api()
    with pytest.raises(SnapshotContractError):
        contracts.AdditiveTotals(bad, 1, 0)


def test_nested_mutation_missing_pair_and_duplicate_currency_reject():
    contracts, entry = api()
    money = contracts.AdditiveMoneyTotals("PHP", Decimal("1.00"))
    for observed, success, failed, rows in (
        (("PHP",), 1, None, ()),
        (("PHP",), 0, 0, (money, money)),
        ((), 0, 0, (money,)),
        (("PHP",), 0, 0, [money]),
    ):
        with pytest.raises(SnapshotContractError):
            contracts.AdditiveTotals(observed, success, failed, rows)
    values = contracts.AdditiveTotals(("PHP",), money=(money,))
    object.__setattr__(money, "attempt_amount", float("inf"))
    with pytest.raises(SnapshotContractError, match="INVALID_MONEY"):
        entry(values, (("consumption.attempt_amount", "PHP"),))


def test_exact_decimal_and_currency_types_reject_aliases():
    from enum import StrEnum

    contracts, _ = api()

    class Currency(StrEnum):
        PHP = "PHP"

    class Amount(Decimal):
        pass

    with pytest.raises(SnapshotContractError):
        contracts.AdditiveMoneyTotals(Currency.PHP, Decimal("1.00"))
    with pytest.raises(SnapshotContractError):
        contracts.AdditiveMoneyTotals("PHP", Amount("1.00"))
