"""Bounded local HTTP wire decoding; domain policy remains service-owned."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
import json
import re
from typing import NoReturn, cast

from cardbi.contracts.report_input import DateWindow, SnapshotContractError
from cardbi.contracts.report_metrics import ReportFilters
from cardbi.local_validation.contracts import (
    LocalErrorCode,
    LocalMerchantKey,
    LocalReportSpec,
    LocalRetryReason,
)

MAX_BODY_BYTES = 65536
MAX_DEPTH = 8
MAX_ARRAY_ITEMS = 100
_FILTERS = frozenset(
    {
        "payment_channel_ids",
        "owning_channel_ids",
        "currencies",
        "card_types",
        "payment_type_ids",
        "three_ds_tags",
    }
)


class RequestDecodeError(ValueError):
    """Safe closed code only, without input values or parser diagnostics."""

    def __init__(self, code: str = "INVALID_CONTRACT") -> None:
        self.code = (
            code
            if code
            in {
                "INVALID_CONTRACT",
                "LIMIT_EXCEEDED",
                LocalErrorCode.FORMAL_COLLECTION_DISABLED.value,
            }
            else "INVALID_CONTRACT"
        )
        super().__init__(self.code)


def _reject(code: str = "INVALID_CONTRACT") -> NoReturn:
    raise RequestDecodeError(code) from None


def _number(_: str) -> NoReturn:
    # No body field in this wire contract is numeric. Never coerce an ID.
    _reject()


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _reject()
        result[key] = value
    return result


def _text(value: object, maximum: int = 255) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        _reject()
    if any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        _reject()
    return value


def _tree(value: object) -> None:
    if isinstance(value, dict):
        if len(value) > 32:
            _reject("LIMIT_EXCEEDED")
        for key, child in value.items():
            _text(key, 128)
            _tree(child)
    elif isinstance(value, list):
        if len(value) > MAX_ARRAY_ITEMS:
            _reject("LIMIT_EXCEEDED")
        for child in value:
            _tree(child)
    elif isinstance(value, str):
        _text(value)
    elif value is not None and type(value) is not bool:
        _reject()


def _body(raw: bytes) -> dict[str, object]:
    if not isinstance(raw, bytes):
        _reject()
    if len(raw) > MAX_BODY_BYTES:
        _reject("LIMIT_EXCEEDED")
    try:
        text = raw.decode("utf-8", errors="strict")
        # Bound nesting before invoking the recursive JSON parser, ignoring quoted brackets.
        depth, quoted, escaped = 0, False, False
        for char in text:
            if quoted:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in "[{":
                depth += 1
                if depth > MAX_DEPTH:
                    _reject("LIMIT_EXCEEDED")
            elif char in "]}":
                depth -= 1
        value: object = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_int=_number,
            parse_float=_number,
            parse_constant=_number,
        )
        _tree(value)
    except (UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, RequestDecodeError):
            raise
        _reject()
    return _object(value)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        _reject()
    return cast(dict[str, object], value)


def _fields(body: dict[str, object], required: set[str], optional: set[str]) -> None:
    if not required <= body.keys() or not body.keys() <= required | optional:
        _reject()


def _mode(body: dict[str, object]) -> None:
    if "mode" in body:
        mode = body["mode"]
        if not isinstance(mode, str):
            _reject()
        if mode != "local_nonformal":
            _reject(LocalErrorCode.FORMAL_COLLECTION_DISABLED.value)


def _window(value: object) -> DateWindow:
    body = _object(value)
    _fields(body, {"start", "end"}, set())
    dates = []
    for name in ("start", "end"):
        text = _text(body[name], 10)
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text) is None:
            _reject()
        dates.append(date.fromisoformat(text))
    return DateWindow(dates[0], dates[1])


def _selection(value: object, maximum: int = 128, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_ARRAY_ITEMS or (nonempty and not value):
        _reject()
    return tuple(_text(item, maximum) for item in value)


@dataclass(frozen=True, slots=True, repr=False)
class PlanRequest:
    spec: LocalReportSpec

    def to_spec(self) -> LocalReportSpec:
        return self.spec


@dataclass(frozen=True, slots=True, repr=False)
class JobRequest:
    plan_id: str
    digest: str
    confirmation: bool


@dataclass(frozen=True, slots=True, repr=False)
class RetryRequest:
    reason: LocalRetryReason
    confirmation: bool
    remote_risk_accepted: bool


@dataclass(frozen=True, slots=True, repr=False)
class EmptyActionRequest:
    pass


@dataclass(frozen=True, slots=True, repr=False)
class Pagination:
    limit: int = 25
    offset: int = 0


@dataclass(frozen=True, slots=True, repr=False)
class DimensionsQuery:
    plan_id: str
    page: Pagination


def decode_plan_request(raw: bytes) -> PlanRequest:
    body = _body(raw)
    _mode(body)
    _fields(
        body,
        {"window", "institution_ids"},
        {"mode", "comparison_window", "filters", "merchant_keys"},
    )
    try:
        window = _window(body["window"])
        comparison = body.get("comparison_window")
        comparison_window = None if comparison is None else _window(comparison)
        institutions = _selection(body["institution_ids"], nonempty=True)
        filters_body = _object(body.get("filters", {}))
        _fields(filters_body, set(), set(_FILTERS))
        selections = {
            name: _selection(filters_body.get(name, []), 3 if name == "currencies" else 128)
            for name in _FILTERS
        }
        filters = ReportFilters(
            window=window,
            institution_ids=institutions,
            merchant_ids=(),
            transaction_types=(),
            payment_channel_ids=selections["payment_channel_ids"],
            owning_channel_ids=selections["owning_channel_ids"],
            currencies=selections["currencies"],
            card_types=selections["card_types"],
            payment_type_ids=selections["payment_type_ids"],
            three_ds_tags=selections["three_ds_tags"],
        )
        keys = body.get("merchant_keys", [])
        if not isinstance(keys, list) or len(keys) > MAX_ARRAY_ITEMS:
            _reject()
        merchants = []
        for item in keys:
            key = _object(item)
            _fields(key, {"institution_id", "merchant_id"}, set())
            merchants.append(
                LocalMerchantKey(_text(key["institution_id"], 128), _text(key["merchant_id"], 255))
            )
        return PlanRequest(
            LocalReportSpec(window, comparison_window, institutions, filters, tuple(merchants))
        )
    except (SnapshotContractError, ValueError) as exc:
        if isinstance(exc, RequestDecodeError):
            raise
        _reject()


def _confirmation(body: dict[str, object]) -> None:
    if body.get("confirmation") is not True:
        _reject()


def decode_job_request(raw: bytes) -> JobRequest:
    body = _body(raw)
    _mode(body)
    _fields(body, {"plan_id", "digest", "confirmation"}, {"mode"})
    _confirmation(body)
    digest = _text(body["digest"], 64)
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        _reject()
    return JobRequest(decode_path_id(body["plan_id"]), digest, True)


def decode_retry_request(raw: bytes) -> RetryRequest:
    body = _body(raw)
    _mode(body)
    _fields(body, {"reason", "confirmation", "remote_risk_accepted"}, {"mode"})
    _confirmation(body)
    risk = body["remote_risk_accepted"]
    if type(risk) is not bool:
        _reject()
    try:
        reason = LocalRetryReason(_text(body["reason"], 128))
    except ValueError:
        _reject()
    return RetryRequest(reason, True, risk)


def decode_empty_action(raw: bytes) -> EmptyActionRequest:
    body = _body(raw)
    _mode(body)
    _fields(body, set(), {"mode"})
    return EmptyActionRequest()


def decode_path_id(value: object) -> str:
    text = _text(value, 128)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", text) is None:
        _reject()
    return text


def decode_pagination(query: Sequence[tuple[str, str]]) -> Pagination:
    if len(query) > 2:
        _reject()
    values = {"limit": 25, "offset": 0}
    seen: set[str] = set()
    for key, value in query:
        if key not in values or key in seen:
            _reject()
        seen.add(key)
        text = _text(value, 7)
        if re.fullmatch(r"0|[1-9][0-9]*", text) is None:
            _reject()
        number = int(text)
        if not (1 <= number <= 100 if key == "limit" else 0 <= number <= 1000000):
            _reject()
        values[key] = number
    return Pagination(**values)


def decode_dimensions_query(query: Sequence[tuple[str, str]]) -> DimensionsQuery:
    if len(query) > 3:
        _reject()
    plan_id: str | None = None
    paging: list[tuple[str, str]] = []
    for key, value in query:
        if key == "plan_id":
            if plan_id is not None:
                _reject()
            plan_id = decode_path_id(value)
        else:
            paging.append((key, value))
    if plan_id is None:
        _reject()
    return DimensionsQuery(plan_id, decode_pagination(paging))
