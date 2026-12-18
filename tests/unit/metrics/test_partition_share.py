"""Closed CARD_TYPE partition arithmetic; genuine cells are test oracles only."""

from dataclasses import FrozenInstanceError
from decimal import Context, Inexact, Rounded, localcontext
from enum import StrEnum
from importlib import import_module

import pytest

from cardbi.contracts.report_input import SnapshotContractError, _canonical, _wire
from cardbi.metrics.calculations import CONSUMPTION_TYPE, evaluate_dimension_share
from tests.unit.metrics.test_calculations import cell


def api():
    calculations = import_module("cardbi.metrics.calculations")
    assert hasattr(calculations, "evaluate_partition_shares"), "partition share entry is missing"
    contracts = import_module("cardbi.contracts.report_partition")
    return contracts, calculations.evaluate_partition_shares


def partition(base):
    """Count sums and exact raw keys independently; no copied rate formula."""
    contracts, _ = api()
    eligible = tuple(c for c in base if c.dimensions.transaction_type == CONSUMPTION_TYPE)
    keys = sorted({c.dimensions.card_type for c in eligible}, key=lambda s: s.encode("utf-8"))
    parts = tuple(
        contracts.PartitionCount(
            (key,),
            sum(c.success_count for c in eligible if c.dimensions.card_type == key),
            sum(c.failed_count for c in eligible if c.dimensions.card_type == key),
        )
        for key in keys
    )
    return contracts.AdditiveCountPartition(
        contracts.PartitionKind.CARD_TYPE,
        sum(c.success_count for c in eligible),
        sum(c.failed_count for c in eligible),
        parts,
    )


def parity(base):
    _, entry = api()
    for item in base:
        item.__post_init__()
    data = partition(base)
    expected = tuple(
        evaluate_dimension_share(
            tuple(
                c
                for c in base
                if c.dimensions.transaction_type == CONSUMPTION_TYPE
                and c.dimensions.card_type == part.key[0]
            ),
            base,
        )
        for part in data.parts
    )
    actual = entry(data)
    assert actual == expected
    assert _canonical(_wire(actual)) == _canonical(_wire(expected))
    return data, actual


def test_crosscurrency_complete_partition_matches_old_dataclasses_and_bytes():
    base = (
        cell(1, 0, card_type="A", currency="PHP"),
        cell(2, 1, card_type="B", currency="USD"),
        cell(4, 3, card_type="A", currency="EUR", merchant_id="other"),
        cell(999, 1, card_type="return-only", transaction_type="退货"),
    )
    data, values = parity(base)
    assert tuple(p.key for p in data.parts) == (("A",), ("B",))
    assert tuple(v.numerator for v in values) == (8, 3)
    assert all(v.denominator == 11 and v.currency is None for v in values)


@pytest.mark.parametrize("base", [(), (cell(9, 4, transaction_type="退货"),)])
def test_empty_eligible_partition_is_empty_not_invented_category(base):
    _, values = parity(base)
    assert values == ()


def test_present_zero_parts_preserve_zero_denominator_values():
    _, values = parity((cell(0, 0, card_type="A"), cell(0, 0, card_type="B")))
    assert len(values) == 2
    assert all(v.numerator == v.denominator == 0 and v.value is None for v in values)
    assert all(v.reason_codes == ("ZERO_DENOMINATOR",) for v in values)


def test_zero_part_with_positive_base_is_observed_zero_share():
    _, values = parity((cell(0, 0, card_type="A"), cell(1, 2, card_type="B")))
    assert values[0].numerator == 0 and values[0].denominator == 3
    assert values[0].value == 0 and values[0].state.value == "available"


def test_raw_unicode_binary_order_not_normalization_or_case_folding():
    keys = ("é", "A ", "😀", "e\u0301", "a", "A")
    data, _ = parity(tuple(cell(1, 1, card_type=key) for key in keys))
    assert tuple(p.key[0] for p in data.parts) == tuple(
        sorted(keys, key=lambda s: s.encode("utf8"))
    )


def test_hostile_decimal_context_and_uint64_boundary():
    with localcontext(Context(prec=2, traps=[Inexact, Rounded])):
        _, values = parity((cell(1, 0, card_type="A"), cell(0, 2, card_type="B")))
    assert str(values[0].value).startswith("0.333333333333333333333333")
    _, boundary = parity((cell(2**64 - 1, 0, card_type="max"),))
    assert boundary[0].value == 1 and boundary[0].denominator == 2**64 - 1


def test_full_partition_retains_101st_group_and_denominator():
    data, values = parity(tuple(cell(1, 0, card_type=f"brand-{i:03}") for i in range(101)))
    assert len(data.parts) == len(values) == 101
    assert all(v.denominator == 101 for v in values)


@pytest.mark.parametrize("kind", ["success", "failed", "terminal"])
def test_actual_old_count_overflow_is_rejected_without_widening(kind):
    first, second = (2**64 - 1, 0), (1, 0)
    if kind == "failed":
        first, second = (0, 2**64 - 1), (0, 1)
    elif kind == "terminal":
        first, second = (2**64 - 1, 0), (0, 1)
    base = (cell(*first, card_type="A"), cell(*second, card_type="B"))
    api()
    with pytest.raises(SnapshotContractError) as old:
        evaluate_dimension_share((base[0],), base)
    with pytest.raises(SnapshotContractError) as new:
        partition(base)
    assert old.value.code == new.value.code == "INVALID_COUNT"


@pytest.mark.parametrize("bad", [True, -1, 2**64, 0.1, "1"])
def test_exact_count_component_types_and_limits(bad):
    m, _ = api()
    with pytest.raises(SnapshotContractError, match="INVALID_COUNT"):
        m.PartitionCount(("A",), bad, 0)
    with pytest.raises(SnapshotContractError, match="INVALID_COUNT"):
        m.AdditiveCountPartition(m.PartitionKind.CARD_TYPE, bad, 0, ())


def test_each_part_terminal_overflow_rejects():
    m, _ = api()
    with pytest.raises(SnapshotContractError, match="INVALID_COUNT"):
        m.PartitionCount(("A",), 2**64 - 1, 1)


@pytest.mark.parametrize(
    "parts,success,failed",
    [
        ((("A", 1, 0),), 2, 0),
        ((("A", 2, 0),), 1, 0),
        ((("A", 1, 0),), 0, 1),
        ((), 1, 0),
    ],
)
def test_component_reconciliation_rejects_missing_extra_and_wrong_composition(
    parts, success, failed
):
    m, _ = api()
    rows = tuple(m.PartitionCount((key,), s, f) for key, s, f in parts)
    with pytest.raises(SnapshotContractError, match="RECONCILIATION_FAILED"):
        m.AdditiveCountPartition(m.PartitionKind.CARD_TYPE, success, failed, rows)


@pytest.mark.parametrize("keys", [("B", "A"), ("A", "A")])
def test_order_or_duplicate_keys_reject_instead_of_silent_sort(keys):
    m, _ = api()
    rows = tuple(m.PartitionCount((key,), 1, 0) for key in keys)
    with pytest.raises(SnapshotContractError):
        m.AdditiveCountPartition(m.PartitionKind.CARD_TYPE, 2, 0, rows)


@pytest.mark.parametrize("key", [[], (), ("A", "B"), ("",), ("x" * 129,), (1,), ("\ud800",)])
def test_closed_single_raw_card_type_key(key):
    m, _ = api()
    with pytest.raises(SnapshotContractError):
        m.PartitionCount(key, 0, 0)


def test_kind_and_tuple_shape_are_closed():
    m, _ = api()
    for kind in ("card_type", "merchant", None, True):
        with pytest.raises(SnapshotContractError):
            m.AdditiveCountPartition(kind, 0, 0, ())
    with pytest.raises(SnapshotContractError):
        m.AdditiveCountPartition(m.PartitionKind.CARD_TYPE, 0, 0, [])
    with pytest.raises(SnapshotContractError):
        m.AdditiveCountPartition(m.PartitionKind.CARD_TYPE, 0, 0, (object(),))


def test_freeze_nested_revalidation_and_no_authority_flag():
    m, entry = api()
    part = m.PartitionCount(("A",), 1, 0)
    data = m.AdditiveCountPartition(m.PartitionKind.CARD_TYPE, 1, 0, (part,))
    assert entry(data)[0].value == 1
    with pytest.raises(FrozenInstanceError):
        data.parts = ()
    assert not hasattr(data, "authorized") and not hasattr(data, "validated")
    object.__setattr__(part, "success_count", 0)
    with pytest.raises(SnapshotContractError, match="RECONCILIATION_FAILED"):
        entry(data)
    object.__setattr__(part, "key", ["A"])
    with pytest.raises(SnapshotContractError):
        entry(data)
    with pytest.raises(SnapshotContractError):
        entry(object())


def test_raw_keys_reject_strenum_aliases():
    m, _ = api()

    class Brand(StrEnum):
        A = "A"

    with pytest.raises(SnapshotContractError):
        m.PartitionCount((Brand.A,), 0, 0)


def test_calls_existing_ratio_only_for_the_partition(monkeypatch):
    m, entry = api()
    calculations = import_module("cardbi.metrics.calculations")
    ratio = calculations._ratio
    calls = []

    def traced(*args):
        calls.append(args)
        return ratio(*args)

    monkeypatch.setattr(calculations, "_ratio", traced)
    data = m.AdditiveCountPartition(
        m.PartitionKind.CARD_TYPE,
        2,
        1,
        (
            m.PartitionCount(("A",), 1, 0),
            m.PartitionCount(("B",), 1, 1),
        ),
    )
    assert len(entry(data)) == 2
    assert calls == [("dimension.share", 1, 3), ("dimension.share", 2, 3)]
