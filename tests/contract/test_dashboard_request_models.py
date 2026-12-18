"""Dashboard wire boundaries, independent of SQL, source and web services."""

import importlib
import json

import pytest

from cardbi.local_validation.api_models import RequestDecodeError


def codec():
    return importlib.import_module("cardbi.local_validation.dashboard.request_models")


def query_body():
    return {
        "snapshot_id": "a" * 64,
        "selection": {
            "scope": {
                "window": {"start": "2026-10-17", "end": "2026-10-18"},
                "comparison_window": None,
                "institution_ids": ["100570000001"],
            },
            "payment_channel_ids": ["001", "支付 / 特殊"],
            "merchant_keys": [{"institution_id": "100570000001", "merchant_id": "000 MID"}],
            "three_ds_tags": ["on 3DS", "non 3DS"],
        },
    }


def wire(value):
    return json.dumps(value, ensure_ascii=False).encode()


def test_query_preserves_opaque_values_and_composite_merchant():
    result = codec().decode_query(wire(query_body()))
    assert result.snapshot_id == "a" * 64
    assert result.selection.payment_channel_ids == ("001", "支付 / 特殊")
    assert result.selection.merchant_keys[0].merchant_id == "000 MID"
    assert result.selection.three_ds_tags == ("non 3DS", "on 3DS")
    assert result.selection.currencies == ()


@pytest.mark.parametrize("where", ["root", "selection", "scope", "window", "merchant"])
def test_unknown_fields_fail_at_each_boundary(where):
    body = query_body()
    targets = {
        "root": body,
        "selection": body["selection"],
        "scope": body["selection"]["scope"],
        "window": body["selection"]["scope"]["window"],
        "merchant": body["selection"]["merchant_keys"][0],
    }
    targets[where]["unapproved"] = True
    with pytest.raises(RequestDecodeError, match="^INVALID_CONTRACT$"):
        codec().decode_query(wire(body))


@pytest.mark.parametrize(
    "raw",
    [
        b'{"snapshot_id":"a","snapshot_id":"b"}',
        b"[]",
        b'{"selection":{"scope":{"institution_ids":[NaN]}}}',
        b"\xff",
        b'{"x":' + b"[" * 20 + b"0" + b"]" * 20 + b"}",
        b" " * 65537,
    ],
    ids=["duplicate", "array-root", "nan", "utf8", "depth", "body-size"],
)
def test_malformed_or_unbounded_json_has_closed_error(raw):
    with pytest.raises(RequestDecodeError) as failure:
        codec().decode_query(raw)
    assert str(failure.value) in {"INVALID_CONTRACT", "LIMIT_EXCEEDED"}


@pytest.mark.parametrize(
    "value",
    [1017, True, None, ["001"], "", "\ud800"],
    ids=["number", "bool", "null", "array", "empty", "surrogate"],
)
def test_identifiers_never_coerce(value):
    body = query_body()
    body["selection"]["payment_channel_ids"] = [value]
    with pytest.raises(RequestDecodeError):
        codec().decode_query(json.dumps(body).encode())


def test_array_and_analysis_date_limits():
    body = query_body()
    body["selection"]["card_types"] = ["Visa"] * 101
    with pytest.raises(RequestDecodeError, match="LIMIT_EXCEEDED"):
        codec().decode_query(wire(body))
    body = query_body()
    body["selection"]["scope"]["window"]["end"] = "2026-11-17"
    with pytest.raises(RequestDecodeError):
        codec().decode_query(wire(body))


def test_noncanonical_week_date_is_not_a_business_date_wire_value():
    body = query_body()
    body["selection"]["scope"]["window"]["start"] = "2026-W42-6"
    with pytest.raises(RequestDecodeError):
        codec().decode_query(wire(body))


@pytest.mark.parametrize("limit", [0, 101, True, "50", 1.0, None])
def test_option_limit_is_bounded_integer(limit):
    with pytest.raises(RequestDecodeError):
        codec().decode_options(
            wire({"query": query_body(), "dimension": "currency", "limit": limit})
        )


def test_options_decode_has_no_cursor_authority_or_source_side_effect():
    result = codec().decode_options(
        wire(
            {"query": query_body(), "dimension": "merchant", "after": "opaque-cursor", "limit": 100}
        )
    )
    assert result.dimension == "merchant"
    assert result.after == "opaque-cursor"
    assert result.limit == 100
    assert (
        codec().decode_options(wire({"query": query_body(), "dimension": "currency"})).limit == 50
    )
    with pytest.raises(RequestDecodeError):
        codec().decode_options(wire({"query": query_body(), "dimension": "raw_pan"}))


def test_collection_wire_keeps_seven_day_once_only_contract():
    scope = query_body()["selection"]["scope"]
    result = codec().decode_collection(wire({"scope": scope, "accepted_once": True}))
    assert result.accepted_once is True
    for patch in (
        {"accepted_once": False},
        {"scope": scope | {"window": {"start": "2026-10-01", "end": "2026-10-08"}}},
    ):
        with pytest.raises(RequestDecodeError):
            codec().decode_collection(wire({"scope": scope, "accepted_once": True} | patch))
