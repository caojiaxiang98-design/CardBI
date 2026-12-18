"""Pure, immutable report inputs and context-independent canonical encoding."""

from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
import hashlib
import json
import re
from typing import NoReturn
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cardbi.contracts.batch import BatchIdentity

CONTRACT_VERSION = "cardbi.report-input.v1"
UNKNOWN = "unknown"


class BuildMode(StrEnum):
    SYNTHETIC = "synthetic"
    QUALIFIED = "qualified"
    LOCAL_NONFORMAL = "local_nonformal"


class SourceTimeState(StrEnum):
    TIMEZONE_UNCONFIRMED = "timezone_unconfirmed"
    CONFIRMED = "confirmed"


class CapabilityState(StrEnum):
    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class SafeCode(StrEnum):
    INVALID_CONTRACT = "INVALID_CONTRACT"
    INVALID_ID = "INVALID_ID"
    INVALID_DIGEST = "INVALID_DIGEST"
    DIGEST_MISMATCH = "DIGEST_MISMATCH"
    INVALID_TIME = "INVALID_TIME"
    INVALID_WINDOW = "INVALID_WINDOW"
    INVALID_MONEY = "INVALID_MONEY"
    INVALID_COUNT = "INVALID_COUNT"
    MUTABLE_VALUE = "MUTABLE_VALUE"
    DUPLICATE_INPUT = "DUPLICATE_INPUT"
    DUPLICATE_DEPENDENCY = "DUPLICATE_DEPENDENCY"
    MISSING_EVIDENCE = "MISSING_EVIDENCE"
    UNQUALIFIED_INPUT = "UNQUALIFIED_INPUT"
    TIMEZONE_UNCONFIRMED = "TIMEZONE_UNCONFIRMED"
    COVERAGE_INCOMPLETE = "COVERAGE_INCOMPLETE"
    COMPARISON_INCOMPLETE = "COMPARISON_INCOMPLETE"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    MAPPING_UNAVAILABLE = "MAPPING_UNAVAILABLE"
    EVENT_UNAVAILABLE = "EVENT_UNAVAILABLE"
    BUCKET_UNAPPROVED = "BUCKET_UNAPPROVED"
    RULE_UNAPPROVED = "RULE_UNAPPROVED"
    ZERO_DENOMINATOR = "ZERO_DENOMINATOR"
    INPUT_MISMATCH = "INPUT_MISMATCH"
    MEMBER_MISMATCH = "MEMBER_MISMATCH"
    CONFLICTING_VERSION = "CONFLICTING_VERSION"
    RECONCILIATION_FAILED = "RECONCILIATION_FAILED"
    BUILD_FAILED = "BUILD_FAILED"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    PUBLICATION_FAILED = "PUBLICATION_FAILED"
    PUBLICATION_CONFLICT = "PUBLICATION_CONFLICT"
    COMMIT_UNKNOWN = "COMMIT_UNKNOWN"
    NOT_PUBLISHED = "NOT_PUBLISHED"
    UNAUTHORIZED = "UNAUTHORIZED"
    LIMIT_UNCONFIGURED = "LIMIT_UNCONFIGURED"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
    UNKNOWN_DIMENSION = "UNKNOWN_DIMENSION"
    PARTIAL_QUARANTINE = "PARTIAL_QUARANTINE"
    OBSERVATION_INCOMPLETE = "OBSERVATION_INCOMPLETE"


class SnapshotContractError(ValueError):
    """Only an allowlisted code, never supplied values, paths or exception details."""

    def __init__(self, code: str) -> None:
        known = isinstance(code, str) and code in SafeCode._value2member_map_
        self.code = str(code) if known else SafeCode.INVALID_CONTRACT.value
        super().__init__(self.code)
        if not known:
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT) from None

    def __repr__(self) -> str:
        return f"SnapshotContractError(code={self.code!r})"


def _reject(code: SafeCode = SafeCode.INVALID_CONTRACT) -> NoReturn:
    raise SnapshotContractError(code) from None


def _text(value: object, maximum: int = 255) -> None:
    if type(value) is not str or not value or len(value) > maximum:
        _reject(SafeCode.INVALID_ID)


def _digest(value: object) -> None:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        _reject(SafeCode.INVALID_DIGEST)


def _utc(value: object) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        _reject(SafeCode.INVALID_TIME)


def _count(value: object, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum or value > 2**64 - 1:
        _reject(SafeCode.INVALID_COUNT)


def _bool(value: object) -> None:
    if type(value) is not bool:
        _reject()


def _enum(value: object, cls: type[StrEnum]) -> None:
    if not isinstance(value, cls):
        _reject()


def _tuple_of(value: object, cls: type[object], *, nonempty: bool = False) -> None:
    if type(value) is not tuple or (nonempty and not value):
        _reject(SafeCode.MUTABLE_VALUE if type(value) is not tuple else SafeCode.MISSING_EVIDENCE)
    if any(not isinstance(item, cls) for item in value):
        _reject()


def _codes(value: tuple[str, ...]) -> None:
    _tuple_of(value, str)
    if any(code not in SafeCode._value2member_map_ for code in value) or len(set(value)) != len(
        value
    ):
        _reject()


def _state(state: CapabilityState, reasons: tuple[str, ...]) -> None:
    _enum(state, CapabilityState)
    _codes(reasons)
    if state is not CapabilityState.AVAILABLE and not reasons:
        _reject(SafeCode.MISSING_EVIDENCE)


def _currency(value: object) -> None:
    if type(value) is not str or re.fullmatch(r"[A-Z]{3}", value) is None:
        _reject()


def _money(value: object) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        _reject(SafeCode.INVALID_MONEY)
    # No Decimal arithmetic: validation must not round under the ambient context.
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        _reject(SafeCode.INVALID_MONEY)
    trailing = 0
    for digit in reversed(digits):
        if digit:
            break
        trailing += 1
    if value and (max(0, -exponent - trailing) > 2 or value.adjusted() > 62):
        _reject(SafeCode.INVALID_MONEY)


def _masked_group(value: str, *, allow_empty: bool = False) -> None:
    if value == "unknown" or allow_empty and value == "":
        return
    _text(value, 128)
    if re.fullmatch(r"[0-9]{0,6}\*+[0-9]{0,4}", value) is None or not any(
        char.isdigit() for char in value
    ):
        _reject()


def decimal_text(value: Decimal, *, money: bool = False) -> str:
    """Finite fixed notation; money is exactly two places without quantize/rounding."""
    if money:
        _money(value)
    elif not isinstance(value, Decimal) or not value.is_finite():
        _reject(SafeCode.INVALID_MONEY)
    if not value:
        return "0.00" if money else "0"
    text = format(value, "f")
    if money:
        whole, _, fraction = text.partition(".")
        return whole + "." + (fraction + "00")[:2]
    return text.rstrip("0").rstrip(".") if "." in text else text


def _time_contract(state: SourceTimeState, timezone_name: str | None) -> None:
    _enum(state, SourceTimeState)
    if state is SourceTimeState.TIMEZONE_UNCONFIRMED:
        if timezone_name is not None:
            _reject(SafeCode.INVALID_TIME)
        return
    _text(timezone_name, 128)
    try:
        ZoneInfo(timezone_name)  # type: ignore[arg-type]
    except ZoneInfoNotFoundError, ValueError, TypeError:
        _reject(SafeCode.INVALID_TIME)


@lru_cache(maxsize=128)
def _field_names(kind: type[object]) -> tuple[str, ...]:
    """Bounded immutable class metadata only; never instances or validation results.

    Actual class objects are keys, so unrelated same-named dataclasses cannot
    alias. Every use below still reads and walks every current instance value.
    """
    if not is_dataclass(kind):
        _reject()
    return tuple(item.name for item in fields(kind))


def _immutable(value: object) -> None:
    if value is None or type(value) in (str, int, bool, date) or isinstance(value, StrEnum):
        return
    if isinstance(value, Decimal):
        if not value.is_finite():
            _reject(SafeCode.INVALID_MONEY)
        return
    if isinstance(value, datetime):
        _utc(value)
        return
    if type(value) is tuple:
        for item in value:
            _immutable(item)
        return
    params = getattr(type(value), "__dataclass_params__", None)
    if is_dataclass(value) and not isinstance(value, type) and params is not None and params.frozen:
        for name in _field_names(type(value)):
            _immutable(getattr(value, name))
        return
    _reject(SafeCode.MUTABLE_VALUE)


class _Contract:
    __slots__ = ()

    def __post_init__(self) -> None:
        _immutable(self)


@dataclass(frozen=True, slots=True)
class DateWindow(_Contract):
    start: date
    end: date

    def __post_init__(self) -> None:
        if type(self.start) is not date or type(self.end) is not date or self.start > self.end:
            _reject(SafeCode.INVALID_WINDOW)


@dataclass(frozen=True, slots=True, repr=False)
class InputSelection(_Contract):
    batch_identity: BatchIdentity
    input_version_id: str
    run_id: str
    raw_sha256: str
    accepted_content_sha256: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.batch_identity, BatchIdentity):
            _reject()
        _text(self.batch_identity.source_resource_id)
        _text(self.batch_identity.institution_id, 128)
        if type(self.batch_identity.business_date) is not date:
            _reject(SafeCode.INVALID_WINDOW)
        _text(self.run_id, 64)
        for value in (self.input_version_id, self.raw_sha256, self.accepted_content_sha256):
            _digest(value)


@dataclass(frozen=True, slots=True)
class DependencyVersion(_Contract):
    kind: str
    version: str
    sha256: str

    def __post_init__(self) -> None:
        _text(self.kind, 128)
        _text(self.version, 64)
        _digest(self.sha256)


def _input_key(value: InputSelection) -> tuple[str, str, date]:
    return (
        value.batch_identity.source_resource_id,
        value.batch_identity.institution_id,
        value.batch_identity.business_date,
    )


def _selections(value: tuple[InputSelection, ...], *, nonempty: bool = True) -> None:
    _tuple_of(value, InputSelection, nonempty=nonempty)
    if len({_input_key(item) for item in value}) != len(value):
        _reject(SafeCode.DUPLICATE_INPUT)
    if len({item.input_version_id for item in value}) != len(value):
        _reject(SafeCode.DUPLICATE_INPUT)


def _dependencies(value: tuple[DependencyVersion, ...]) -> None:
    _tuple_of(value, DependencyVersion)
    if len({item.kind for item in value}) != len(value):
        _reject(SafeCode.DUPLICATE_DEPENDENCY)


@dataclass(frozen=True, slots=True, repr=False)
class ReportInputManifest(_Contract):
    contract_version: str
    mode: BuildMode
    inputs: tuple[InputSelection, ...]
    dependencies: tuple[DependencyVersion, ...]
    cutoff_utc: datetime
    source_time_state: SourceTimeState
    confirmed_source_timezone: str | None
    qualification_id: str | None
    manifest_sha256: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _enum(self.mode, BuildMode)
        # Local Python analysis inputs have their own wire domain. Formal v1
        # cannot acquire local semantics merely by decoding the expanded enum.
        expected_version = (
            "cardbi.local-report-input.v1"
            if self.mode is BuildMode.LOCAL_NONFORMAL
            else CONTRACT_VERSION
        )
        if self.contract_version != expected_version:
            _reject()
        _selections(self.inputs)
        _dependencies(self.dependencies)
        _utc(self.cutoff_utc)
        _time_contract(self.source_time_state, self.confirmed_source_timezone)
        if self.mode is BuildMode.QUALIFIED:
            _text(self.qualification_id, 64)
        elif (
            self.qualification_id is not None or self.source_time_state is SourceTimeState.CONFIRMED
        ):
            _reject(SafeCode.UNQUALIFIED_INPUT)
        _digest(self.manifest_sha256)
        object.__setattr__(self, "inputs", tuple(sorted(self.inputs, key=_input_key)))
        object.__setattr__(
            self, "dependencies", tuple(sorted(self.dependencies, key=lambda d: d.kind))
        )


def _wire(value: object, *, money: bool = False) -> object:
    # Exact primitive types only: StrEnum, datetime/date and Decimal keep their
    # existing validation/encoding paths. No instance value/result is cached.
    if value is None or type(value) in (str, int, bool):
        return value
    if isinstance(value, datetime):
        _utc(value)
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, Decimal):
        return decimal_text(value, money=money)
    if isinstance(value, StrEnum):
        return value.value
    if type(value) is tuple:
        return [_wire(item, money=money) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            name: _wire(
                getattr(value, name),
                money=(
                    name in ("amount", "attempt_amount", "success_amount", "three_ds_fee", "edges")
                    or (
                        type(value).__name__ == "MetricValue"
                        and getattr(value, "currency", None) is not None
                        and name in ("numerator", "denominator", "value")
                    )
                ),
            )
            for name in _field_names(type(value))
        }
    _reject()


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def canonical_manifest(manifest: ReportInputManifest) -> bytes:
    """Sorted UTF-8 JSON, domain separated, with the manifest hash excluded."""
    if not isinstance(manifest, ReportInputManifest):
        _reject()
    manifest.__post_init__()
    payload = {
        item.name: _wire(getattr(manifest, item.name))
        for item in fields(manifest)
        if item.name != "manifest_sha256"
    }
    payload["domain"] = manifest.contract_version
    return _canonical(payload)


def verify_manifest(manifest: ReportInputManifest) -> None:
    """Check structure and digest; a qualification ID still requires a reviewed receipt."""
    if hashlib.sha256(canonical_manifest(manifest)).hexdigest() != manifest.manifest_sha256:
        _reject(SafeCode.DIGEST_MISMATCH)
