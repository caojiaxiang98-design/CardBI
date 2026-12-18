"""Pure dimensions wire contract; no plan existence or authority is implied."""

from dataclasses import FrozenInstanceError
from itertools import permutations

import pytest

from cardbi.local_validation import api_models as models


@pytest.mark.parametrize(
    ("paging", "limit", "offset"),
    [
        ([], 25, 0),
        ([("limit", "1")], 1, 0),
        ([("offset", "0")], 25, 0),
        ([("limit", "100"), ("offset", "1000000")], 100, 1000000),
    ],
)
def test_dimensions_preserves_id_and_paging_defaults_and_bounds(paging, limit, offset):
    for pairs in permutations([("plan_id", "000_Plan-1"), *paging]):
        result = models.decode_dimensions_query(pairs)
        assert isinstance(result, models.DimensionsQuery)
        assert result.plan_id == "000_Plan-1"
        assert isinstance(result.page, models.Pagination)
        assert (result.page.limit, result.page.offset) == (limit, offset)


def test_dimensions_dto_is_frozen_and_hides_values():
    result = models.decode_dimensions_query([("plan_id", "private_plan")])
    assert "private_plan" not in repr(result)
    with pytest.raises(FrozenInstanceError):
        result.plan_id = "changed"


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "a b",
        "../x",
        "a/b",
        "a\\b",
        "%2f",
        ".",
        "a\x00",
        "a\n",
        "a\x7f",
        "a\ud800",
        "计划",
        "a" * 129,
        None,
        True,
        1,
        b"plan",
    ],
)
def test_dimensions_rejects_unsafe_or_nonstring_plan_id(value):
    with pytest.raises(models.RequestDecodeError, match="^INVALID_CONTRACT$"):
        models.decode_dimensions_query([("plan_id", value)])


def test_dimensions_accepts_maximum_length_path_id():
    result = models.decode_dimensions_query([("plan_id", "A" * 128)])
    assert result.plan_id == "A" * 128


@pytest.mark.parametrize(
    "pairs",
    [
        [],
        [("limit", "25")],
        [("plan_id", "a"), ("plan_id", "a")],
        [("plan_id", "a"), ("sort", "value")],
        [("plan_id", "a"), ("institution_ids", "x")],
        [("plan_id", "a"), ("limit", "1"), ("limit", "1")],
        [("plan_id", "a"), ("offset", "0"), ("offset", "0")],
        [("plan_id", "a"), ("limit", "1"), ("offset", "0"), ("plan_id", "a")],
        [(None, "a")],
        [(1, "a")],
        [("plan_id", "a"), ("limit\n", "1")],
    ],
)
def test_dimensions_rejects_missing_duplicate_unknown_or_excess_pairs(pairs):
    with pytest.raises(models.RequestDecodeError, match="^INVALID_CONTRACT$"):
        models.decode_dimensions_query(pairs)


@pytest.mark.parametrize("key", ["limit", "offset"])
@pytest.mark.parametrize(
    "value",
    ["", " ", "01", "-1", "+1", "1.0", "1e2", "１", "1\n", "1\x00", "99999999", None, True, 1],
)
def test_dimensions_rejects_noncanonical_pagination(key, value):
    with pytest.raises(models.RequestDecodeError, match="^INVALID_CONTRACT$"):
        models.decode_dimensions_query([("plan_id", "plan"), (key, value)])


@pytest.mark.parametrize(
    ("key", "value"), [("limit", "0"), ("limit", "101"), ("offset", "1000001")]
)
def test_dimensions_rejects_pagination_overflow(key, value):
    with pytest.raises(models.RequestDecodeError, match="^INVALID_CONTRACT$"):
        models.decode_dimensions_query([("plan_id", "plan"), (key, value)])


def test_dimensions_leaves_callers_pairs_unchanged():
    pairs = [("offset", "2"), ("plan_id", "plan"), ("limit", "3")]
    models.decode_dimensions_query(pairs)
    assert pairs == [("offset", "2"), ("plan_id", "plan"), ("limit", "3")]
