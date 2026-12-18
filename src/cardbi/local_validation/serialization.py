"""Strict local v1 JSON codec, with no source/storage/publication authority.

Wire is exactly shared _wire(LocalReportEnvelope): UTF-8 compact sorted JSON,
UTC microseconds/Z, fixed decimal strings, arrays for immutable tuples. Decode
accepts bytes/text or an exact JSON dict from a driver. Whitespace/key order may
vary; values/schema must reproduce that canonical wire exactly. Shared model
decoding is reused, but its permissive nested parsing is never accepted silently.
"""

from collections.abc import Callable
from dataclasses import fields
from datetime import date, datetime
import json
from typing import cast

from cardbi.contracts.report_input import (
    BuildMode,
    DependencyVersion,
    SafeCode,
    SnapshotContractError,
    _canonical,
    _count,
    _reject,
    _utc,
    _wire,
)
from cardbi.local_validation.contracts import (
    LOCAL_REPORT_INPUT_VERSION,
    LocalInputReceipt,
    LocalLaunchKey,
    LocalMerchantKey,
    LocalPolicy,
    LocalReportEnvelope,
    LocalReportProvenance,
    LocalReportSpec,
    LocalReuseKey,
)
from cardbi.local_validation.report_builder import validate_local_report_envelope
from cardbi.reporting.serialization import report_model_from_json

MAX_PAYLOAD_BYTES = LocalPolicy().max_html_bytes
_MAX_DEPTH = 32  # v1 shape is shallower; refuse recursive/unbounded arbitrary nesting.


def _guard[T](operation: Callable[[], T]) -> T:
    # Raise outside the handlers: no retained payload-bearing exception context.
    code: str = SafeCode.INVALID_CONTRACT.value
    try:
        return operation()
    except SnapshotContractError as error:
        code = error.code
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        ArithmeticError,
        RecursionError,
    ):
        pass
    raise SnapshotContractError(code) from None


def _object(value: object) -> dict[str, object]:
    if type(value) is not dict:
        _reject()
    return cast(dict[str, object], value)


def _fields(value: object, names: tuple[str, ...]) -> dict[str, object]:
    item = _object(value)
    if set(item) != set(names):
        _reject()
    return item


def _array(value: object) -> list[object]:
    if type(value) is not list:
        _reject()
    return cast(list[object], value)


def _string(value: object) -> str:
    if type(value) is not str:
        _reject()
    return value


def _integer(value: object) -> int:
    _count(value)
    return cast(int, value)


def _timestamp(value: object) -> datetime:
    parsed = datetime.fromisoformat(_string(value))
    _utc(parsed)
    return parsed


def _json_tree(value: object, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        _reject()
    if type(value) is dict:
        for key, child in cast(dict[object, object], value).items():
            _string(key)
            _json_tree(child, depth + 1)
    elif type(value) is list:
        for child in cast(list[object], value):
            _json_tree(child, depth + 1)
    elif value is not None and type(value) not in (str, int, bool):
        _reject()


def _bounded_json(value: object) -> bytes:
    _json_tree(value)
    output = bytearray()
    encoder = json.JSONEncoder(
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    for chunk in encoder.iterencode(value):
        data = chunk.encode("utf-8")
        if len(output) + len(data) > MAX_PAYLOAD_BYTES:
            _reject(SafeCode.LIMIT_EXCEEDED)
        output.extend(data)
    return bytes(output)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _reject()
        result[key] = value
    return result


def _reject_number(value: str) -> object:
    _reject()


def _payload(value: object) -> dict[str, object]:
    if type(value) is str or type(value) is bytes:
        if len(value) > MAX_PAYLOAD_BYTES:
            _reject(SafeCode.LIMIT_EXCEEDED)
        raw = value.encode("utf-8") if isinstance(value, str) else value
        if len(raw) > MAX_PAYLOAD_BYTES:
            _reject(SafeCode.LIMIT_EXCEEDED)
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    item = _object(value)
    _bounded_json(item)
    return item


def _dependency(value: object) -> DependencyVersion:
    item = _fields(value, tuple(field.name for field in fields(DependencyVersion)))
    return DependencyVersion(
        _string(item["kind"]), _string(item["version"]), _string(item["sha256"])
    )


def _receipt(value: object) -> LocalInputReceipt:
    item = _fields(value, tuple(field.name for field in fields(LocalInputReceipt)))
    reuse = _fields(item["reuse_key"], tuple(field.name for field in fields(LocalReuseKey)))
    launch = _fields(reuse["launch_key"], tuple(field.name for field in fields(LocalLaunchKey)))
    launch_key = LocalLaunchKey(
        BuildMode(_string(launch["mode"])),
        _string(launch["source"]),
        _string(launch["institution_id"]),
        date.fromisoformat(_string(launch["business_date"])),
    )
    reuse_key = LocalReuseKey(
        launch_key,
        _string(reuse["binding_generation"]),
        _string(reuse["artifact_sha256"]),
        _string(reuse["capability_sha256"]),
        _string(reuse["parser_version"]),
        _string(reuse["dedup_version"]),
    )
    return LocalInputReceipt(
        _string(item["receipt_id"]),
        _string(item["input_version_id"]),
        _string(item["attempt_id"]),
        reuse_key,
        _string(item["raw_sha256"]),
        _string(item["accepted_content_sha256"]),
        _string(item["member_sha256"]),
        _timestamp(item["committed_at_utc"]),
        _integer(item["raw_count"]),
        _integer(item["accepted_count"]),
        _integer(item["duplicate_count"]),
    )


def _decode(item: dict[str, object]) -> LocalReportEnvelope:
    root = _fields(item, tuple(field.name for field in fields(LocalReportEnvelope)))
    if (
        root["mode"] != BuildMode.LOCAL_NONFORMAL.value
        or root["contract_version"] != LOCAL_REPORT_INPUT_VERSION
    ):
        _reject()
    model = report_model_from_json(_object(root["model"]))
    request = _fields(root["request"], tuple(field.name for field in fields(LocalReportSpec)))
    keys = []
    for value in _array(request["merchant_keys"]):
        key = _fields(value, tuple(field.name for field in fields(LocalMerchantKey)))
        keys.append(LocalMerchantKey(_string(key["institution_id"]), _string(key["merchant_id"])))
    # Reuse core decoded windows/filters; canonical equality below requires every
    # independently supplied local request field to match, with no ignored extras.
    spec = LocalReportSpec(
        model.request.window,
        model.request.comparison_window,
        tuple(_string(value) for value in _array(request["institution_ids"])),
        model.request.filters,
        tuple(keys),
    )
    provenance = _fields(
        root["provenance"], tuple(field.name for field in fields(LocalReportProvenance))
    )
    result = LocalReportEnvelope(
        BuildMode.LOCAL_NONFORMAL,
        _string(root["snapshot_id"]),
        spec,
        model,
        LocalReportProvenance(
            tuple(_receipt(value) for value in _array(provenance["receipts"])),
            tuple(_dependency(value) for value in _array(provenance["dependencies"])),
            _timestamp(provenance["generated_at_utc"]),
        ),
    )
    if _canonical(_wire(result)) != _canonical(item):
        _reject()
    validate_local_report_envelope(result)
    return result


def local_report_envelope_from_json(value: object) -> LocalReportEnvelope:
    """Strict local JSON bytes/text/driver-dict decode, with safe closed errors."""
    return _guard(lambda: _decode(_payload(value)))


def local_report_envelope_to_json(envelope: LocalReportEnvelope) -> bytes:
    """Canonical bounded UTF-8 wire; nested DTO validity is rechecked on encode."""

    def encode() -> bytes:
        if not isinstance(envelope, LocalReportEnvelope):
            _reject()
        payload = _wire(envelope)
        output = _bounded_json(payload)
        _decode(_object(payload))
        return output

    return _guard(encode)


__all__ = ["local_report_envelope_from_json", "local_report_envelope_to_json"]
