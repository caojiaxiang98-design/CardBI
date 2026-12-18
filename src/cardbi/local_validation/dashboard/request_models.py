"""Closed dashboard HTTP decoding; no query, cursor, or source authority."""

from dataclasses import dataclass
from datetime import date
import json
from typing import NoReturn, cast

from cardbi.contracts.report_input import DateWindow, SnapshotContractError
from cardbi.local_validation.api_models import MAX_BODY_BYTES, RequestDecodeError
from cardbi.local_validation.contracts import LocalMerchantKey
from .contracts import CollectionSpec, DashboardQuery, DashboardScope, DashboardSelection

DIMENSIONS = frozenset(
    {
        "payment_channel_id",
        "owning_channel_id",
        "merchant",
        "currency",
        "card_type",
        "payment_type_id",
        "three_ds_tag",
    }
)
FILTERS = frozenset(
    {
        "payment_channel_ids",
        "owning_channel_ids",
        "currencies",
        "card_types",
        "payment_type_ids",
        "three_ds_tags",
    }
)


def _reject(code: str = "INVALID_CONTRACT") -> NoReturn:
    raise RequestDecodeError(code) from None


def _pairs(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            _reject()
        result[key] = value
    return result


def _integer(value: str) -> int:
    if len(value) > 3:
        _reject()
    return int(value)


def _noninteger(_: str) -> NoReturn:
    _reject()


def _text(value: object, maximum: int = 255) -> str:
    if type(value) is not str:
        _reject()
    result = value
    if (
        not result
        or len(result) > maximum
        or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in result)
    ):
        _reject()
    return result


def _tree(value: object, depth: int = 0) -> None:
    if depth > 8:
        _reject("LIMIT_EXCEEDED")
    if type(value) is dict:
        body = cast(dict[str, object], value)
        if len(body) > 32:
            _reject("LIMIT_EXCEEDED")
        for key, child in body.items():
            _text(key, 128)
            _tree(child, depth + 1)
    elif type(value) is list:
        items = cast(list[object], value)
        if len(items) > 100:
            _reject("LIMIT_EXCEEDED")
        for child in items:
            _tree(child, depth + 1)
    elif type(value) is str:
        _text(value, 2048)
    elif value is not None and type(value) not in (int, bool):
        _reject()


def _object(
    value: object, required: set[str], optional: set[str] | frozenset[str] = frozenset()
) -> dict[str, object]:
    if type(value) is not dict:
        _reject()
    result = cast(dict[str, object], value)
    if not required <= result.keys() or not result.keys() <= required | optional:
        _reject()
    return result


def _body(raw: bytes) -> object:
    if type(raw) is not bytes:
        _reject()
    if len(raw) > MAX_BODY_BYTES:
        _reject("LIMIT_EXCEEDED")
    try:
        result: object = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_int=_integer,
            parse_float=_noninteger,
            parse_constant=_noninteger,
        )
        _tree(result)
        return result
    except RequestDecodeError:
        raise
    except ValueError, UnicodeError, RecursionError:
        _reject()


def _window(value: object) -> DateWindow:
    body = _object(value, {"start", "end"})
    try:
        start, end = _text(body["start"], 10), _text(body["end"], 10)
        if len(start) != 10 or len(end) != 10:
            _reject()
        start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
        if start_date.isoformat() != start or end_date.isoformat() != end:
            _reject()
        return DateWindow(start_date, end_date)
    except ValueError, SnapshotContractError:
        _reject()


def _strings(value: object) -> tuple[str, ...]:
    if type(value) is not list:
        _reject()
    return tuple(_text(item, 128) for item in cast(list[object], value))


def _scope(value: object) -> DashboardScope:
    body = _object(value, {"window", "institution_ids"}, {"comparison_window"})
    comparison = body.get("comparison_window")
    return DashboardScope(
        _window(body["window"]),
        None if comparison is None else _window(comparison),
        _strings(body["institution_ids"]),
    )


def _query(value: object) -> DashboardQuery:
    body = _object(value, {"snapshot_id", "selection"})
    selection = _object(body["selection"], {"scope"}, FILTERS | {"merchant_keys"})
    keys = selection.get("merchant_keys", [])
    if type(keys) is not list:
        _reject()
    merchants: list[LocalMerchantKey] = []
    for key in cast(list[object], keys):
        merchant = _object(key, {"institution_id", "merchant_id"})
        merchants.append(
            LocalMerchantKey(
                _text(merchant["institution_id"], 128), _text(merchant["merchant_id"], 255)
            )
        )
    return DashboardQuery(
        _text(body["snapshot_id"], 64),
        DashboardSelection(
            scope=_scope(selection["scope"]),
            merchant_keys=tuple(merchants),
            **{name: _strings(selection.get(name, [])) for name in FILTERS},
        ),
    )


def decode_query(raw: bytes) -> DashboardQuery:
    try:
        return _query(_body(raw))
    except SnapshotContractError as error:
        _reject("LIMIT_EXCEEDED" if error.code == "LIMIT_EXCEEDED" else "INVALID_CONTRACT")


@dataclass(frozen=True, slots=True)
class OptionsRequest:
    query: DashboardQuery
    dimension: str
    after: str | None
    limit: int


def decode_options(raw: bytes) -> OptionsRequest:
    try:
        body = _object(_body(raw), {"query", "dimension"}, {"after", "limit"})
        dimension = _text(body["dimension"], 32)
        if dimension not in DIMENSIONS:
            _reject()
        limit = body.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 100:
            _reject()
        after = body.get("after")
        return OptionsRequest(
            _query(body["query"]),
            dimension,
            None if after is None else _text(after, 2048),
            limit,
        )
    except SnapshotContractError as error:
        _reject("LIMIT_EXCEEDED" if error.code == "LIMIT_EXCEEDED" else "INVALID_CONTRACT")


def decode_collection(raw: bytes) -> CollectionSpec:
    try:
        body = _object(_body(raw), {"scope", "accepted_once"})
        if type(body["accepted_once"]) is not bool:
            _reject()
        return CollectionSpec(_scope(body["scope"]), body["accepted_once"])
    except SnapshotContractError as error:
        _reject("LIMIT_EXCEEDED" if error.code == "LIMIT_EXCEEDED" else "INVALID_CONTRACT")


def decode_build(raw: bytes) -> DashboardScope:
    """Analysis-only scope; no consent, source budget or bucket policy fields."""
    try:
        return _scope(_object(_body(raw), {"scope"})["scope"])
    except SnapshotContractError as error:
        _reject("LIMIT_EXCEEDED" if error.code == "LIMIT_EXCEEDED" else "INVALID_CONTRACT")


@dataclass(frozen=True, slots=True)
class OptionsBatchRequest:
    query: DashboardQuery
    limit: int


def decode_options_batch(raw: bytes) -> OptionsBatchRequest:
    try:
        body = _object(_body(raw), {"query"}, {"limit"})
        limit = body.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= 100:
            _reject()
        return OptionsBatchRequest(_query(body["query"]), limit)
    except SnapshotContractError as error:
        _reject("LIMIT_EXCEEDED" if error.code == "LIMIT_EXCEEDED" else "INVALID_CONTRACT")
