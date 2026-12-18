"""Frozen Round 3 P0 capability-validation campaign contract."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from types import MappingProxyType
from typing import Final, Self, cast

from cardbi.connector.smartbi.command import resolve_source_resource_id
from cardbi.contracts import BatchIdentity


_CONTRACT_VERSION: Final = 1
_CAMPAIGN_ID: Final = "round3-p0-capability-validation-v1"
_TIMEZONE: Final = "Asia/Shanghai"
_SOURCE_TIMESTAMP_SEMANTICS: Final = "timezone_unconfirmed"
_SOURCE_ALIAS: Final = "card_order2.v1"
_CREATED_AT_UTC: Final = datetime(2026, 10, 8, tzinfo=timezone.utc)
_CREATED_BY: Final = "cardbi.round3.p0.contract"
_FIRST_BUSINESS_DATE: Final = date(2026, 8, 1)
_LAST_BUSINESS_DATE: Final = date(2026, 8, 7)
_INSTITUTION_VALUES: Final = (
    ("100570000001", "AUB"),
    ("101590000109", "SwiftPass(HongKong)"),
)
_MANIFEST_FIELDS: Final = (
    "contract_version",
    "campaign_id",
    "timezone",
    "source_timestamp_semantics",
    "institutions",
    "units",
    "created_at_utc",
    "created_by",
    "manifest_sha256",
)
_INSTITUTION_FIELDS: Final = ("institution_id", "name")
_UNIT_FIELDS: Final = (
    "ordinal",
    "batch_identity",
    "source_parameters",
    "limit",
)
_BATCH_FIELDS: Final = (
    "source_resource_id",
    "institution_id",
    "business_date",
)
_SOURCE_PARAMETER_FIELDS: Final = (
    "source_alias",
    "institution_id",
    "start_date",
    "end_date",
)


@dataclass(frozen=True, slots=True)
class P0Institution:
    """One member of the versioned closed P0 institution registry."""

    institution_id: str
    name: str

    def __post_init__(self) -> None:
        _require_exact_nonempty_string("institution_id", self.institution_id)
        _require_exact_nonempty_string("name", self.name)


@dataclass(frozen=True, slots=True)
class P0Unit:
    """One source resource, institution, and China-time business date."""

    ordinal: int
    batch_identity: BatchIdentity
    source_alias: str
    start_date: date
    end_date: date
    limit: None

    def __post_init__(self) -> None:
        if type(self.ordinal) is not int:
            raise TypeError("ordinal must be an integer")
        if self.ordinal <= 0:
            raise ValueError("ordinal must be positive")
        if type(self.batch_identity) is not BatchIdentity:
            raise TypeError("batch_identity must be an exact BatchIdentity")
        _validate_batch_identity(self.batch_identity)
        _require_exact_nonempty_string("source_alias", self.source_alias)
        if type(self.start_date) is not date:
            raise TypeError("start_date must be an exact date")
        if type(self.end_date) is not date:
            raise TypeError("end_date must be an exact date")
        if self.limit is not None:
            raise TypeError("limit must be None")

        approved_resource = resolve_source_resource_id(self.source_alias)
        if self.batch_identity.source_resource_id != approved_resource:
            raise ValueError("batch_identity source is not in the approved registry")
        if not (self.start_date == self.end_date == self.batch_identity.business_date):
            raise ValueError("source controls must select exactly one business date")

    @property
    def source_parameters(self) -> Mapping[str, str]:
        """Return the immutable Round 2 source-control mapping for this unit."""
        business_date = self.batch_identity.business_date.isoformat()
        return MappingProxyType(
            {
                "source_alias": self.source_alias,
                "institution_id": self.batch_identity.institution_id,
                "start_date": business_date,
                "end_date": business_date,
            }
        )


@dataclass(frozen=True, slots=True)
class P0CampaignManifest:
    """Immutable canonical definition of the exact Round 3 P0 campaign."""

    contract_version: int
    campaign_id: str
    timezone: str
    source_timestamp_semantics: str
    institutions: tuple[P0Institution, ...]
    units: tuple[P0Unit, ...]
    created_at_utc: datetime
    created_by: str
    manifest_sha256: str

    def __post_init__(self) -> None:
        self._validate_runtime_types()
        self._validate_scope()
        self._validate_digest()

    @classmethod
    def create(
        cls,
        *,
        contract_version: int,
        campaign_id: str,
        timezone: str,
        source_timestamp_semantics: str,
        institutions: tuple[P0Institution, ...],
        units: tuple[P0Unit, ...],
        created_at_utc: datetime,
        created_by: str,
    ) -> Self:
        """Create a validated manifest and derive its canonical digest."""
        candidate = object.__new__(cls)
        object.__setattr__(candidate, "contract_version", contract_version)
        object.__setattr__(candidate, "campaign_id", campaign_id)
        object.__setattr__(candidate, "timezone", timezone)
        object.__setattr__(candidate, "source_timestamp_semantics", source_timestamp_semantics)
        object.__setattr__(candidate, "institutions", institutions)
        object.__setattr__(candidate, "units", units)
        object.__setattr__(candidate, "created_at_utc", created_at_utc)
        object.__setattr__(candidate, "created_by", created_by)
        object.__setattr__(candidate, "manifest_sha256", "0" * 64)
        candidate._validate_runtime_types()
        candidate._validate_scope()
        digest = hashlib.sha256(candidate._canonical_body_bytes_unchecked()).hexdigest()
        return cls(
            contract_version=contract_version,
            campaign_id=campaign_id,
            timezone=timezone,
            source_timestamp_semantics=source_timestamp_semantics,
            institutions=institutions,
            units=units,
            created_at_utc=created_at_utc,
            created_by=created_by,
            manifest_sha256=digest,
        )

    @classmethod
    def from_json_bytes(cls, data: bytes) -> Self:
        """Read only the exact canonical UTF-8 representation of Contract v1."""
        if type(data) is not bytes:
            raise TypeError("data must be exact bytes")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("manifest must be UTF-8") from error
        if text.startswith("\ufeff"):
            raise ValueError("manifest must not contain a UTF-8 BOM")
        try:
            raw = json.loads(
                text,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_json_constant,
            )
        except json.JSONDecodeError as error:
            raise ValueError("manifest must be valid JSON") from error
        if type(raw) is not dict:
            raise ValueError("manifest must be a JSON object")
        _require_fields(raw, _MANIFEST_FIELDS, "manifest")
        _validate_raw_digest(raw)

        institutions_raw = raw["institutions"]
        units_raw = raw["units"]
        if type(institutions_raw) is not list:
            raise TypeError("institutions must be a JSON array")
        if type(units_raw) is not list:
            raise TypeError("units must be a JSON array")

        manifest = cls(
            contract_version=cast(int, raw["contract_version"]),
            campaign_id=cast(str, raw["campaign_id"]),
            timezone=cast(str, raw["timezone"]),
            source_timestamp_semantics=cast(str, raw["source_timestamp_semantics"]),
            institutions=tuple(_parse_institution(value) for value in institutions_raw),
            units=tuple(_parse_unit(value) for value in units_raw),
            created_at_utc=_parse_utc_timestamp(raw["created_at_utc"]),
            created_by=cast(str, raw["created_by"]),
            manifest_sha256=cast(str, raw["manifest_sha256"]),
        )
        if manifest.to_json_bytes() != data:
            raise ValueError("manifest must use the canonical JSON encoding")
        return manifest

    def canonical_body_bytes(self) -> bytes:
        """Return canonical bytes covered by ``manifest_sha256``."""
        self._validate_runtime_types()
        self._validate_scope()
        return self._canonical_body_bytes_unchecked()

    def to_json_bytes(self) -> bytes:
        """Return the complete canonical manifest with the digest last."""
        self.verify_integrity()
        value = self._body_mapping()
        value["manifest_sha256"] = self.manifest_sha256
        return _json_bytes(value)

    def verify_integrity(self) -> None:
        """Reject in-memory changes, including changes made by object bypasses."""
        self._validate_runtime_types()
        self._validate_digest()
        self._validate_scope()

    def _validate_runtime_types(self) -> None:
        if type(self.contract_version) is not int:
            raise TypeError("contract_version must be an integer")
        _require_exact_nonempty_string("campaign_id", self.campaign_id)
        _require_exact_nonempty_string("timezone", self.timezone)
        _require_exact_nonempty_string(
            "source_timestamp_semantics", self.source_timestamp_semantics
        )
        if type(self.institutions) is not tuple:
            raise TypeError("institutions must be an exact tuple")
        for institution in self.institutions:
            if type(institution) is not P0Institution:
                raise TypeError("institutions must contain exact P0Institution values")
            institution.__post_init__()
        if type(self.units) is not tuple:
            raise TypeError("units must be an exact tuple")
        for unit in self.units:
            if type(unit) is not P0Unit:
                raise TypeError("units must contain exact P0Unit values")
            unit.__post_init__()
        if type(self.created_at_utc) is not datetime:
            raise TypeError("created_at_utc must be an exact datetime")
        if (
            self.created_at_utc.tzinfo is None
            or self.created_at_utc.utcoffset() != timedelta(0)
            or self.created_at_utc.microsecond != 0
        ):
            raise ValueError("created_at_utc must be whole-second UTC")
        _require_exact_nonempty_string("created_by", self.created_by)
        _require_exact_nonempty_string("manifest_sha256", self.manifest_sha256)

    def _validate_scope(self) -> None:
        if self.contract_version != _CONTRACT_VERSION:
            raise ValueError("contract_version is not P0 Campaign Contract v1")
        if self.campaign_id != _CAMPAIGN_ID:
            raise ValueError("campaign_id is not the approved Round 3 campaign")
        if self.timezone != _TIMEZONE:
            raise ValueError("timezone must be Asia/Shanghai")
        if self.source_timestamp_semantics != _SOURCE_TIMESTAMP_SEMANTICS:
            raise ValueError("source_timestamp_semantics must be timezone_unconfirmed")
        if (
            tuple(
                (institution.institution_id, institution.name) for institution in self.institutions
            )
            != _INSTITUTION_VALUES
        ):
            raise ValueError("institutions must match the closed canonical registry")
        if len(self.units) != 14:
            raise ValueError("units must contain exactly 14 values")

        identities = tuple(unit.batch_identity for unit in self.units)
        if len(set(identities)) != len(identities):
            raise ValueError("units contain a duplicate batch identity")
        expected = _expected_batch_identities()
        if set(identities) != set(expected):
            raise ValueError("units must match the exact seven-day two-institution scope")
        if identities != expected:
            raise ValueError("units must use canonical order by business date and institution")
        if tuple(unit.ordinal for unit in self.units) != tuple(range(1, 15)):
            raise ValueError("unit ordinals must be canonical integers 1 through 14")

    def _validate_digest(self) -> None:
        if not _is_sha256(self.manifest_sha256):
            raise ValueError("manifest_sha256 must be lowercase SHA-256")
        actual = hashlib.sha256(self._canonical_body_bytes_unchecked()).hexdigest()
        if self.manifest_sha256 != actual:
            raise ValueError("manifest_sha256 does not match the canonical manifest")

    def _canonical_body_bytes_unchecked(self) -> bytes:
        return _json_bytes(self._body_mapping())

    def _body_mapping(self) -> dict[str, object]:
        return {
            "contract_version": self.contract_version,
            "campaign_id": self.campaign_id,
            "timezone": self.timezone,
            "source_timestamp_semantics": self.source_timestamp_semantics,
            "institutions": [
                {
                    "institution_id": institution.institution_id,
                    "name": institution.name,
                }
                for institution in self.institutions
            ],
            "units": [_unit_mapping(unit) for unit in self.units],
            "created_at_utc": _format_utc_timestamp(self.created_at_utc),
            "created_by": self.created_by,
        }


def build_round3_manifest() -> P0CampaignManifest:
    """Build a fresh immutable copy of the exact Round 3 P0 manifest."""
    institutions = tuple(
        P0Institution(institution_id=institution_id, name=name)
        for institution_id, name in _INSTITUTION_VALUES
    )
    resource_id = resolve_source_resource_id(_SOURCE_ALIAS)
    units: list[P0Unit] = []
    ordinal = 1
    current = _FIRST_BUSINESS_DATE
    while current <= _LAST_BUSINESS_DATE:
        for institution in institutions:
            units.append(
                P0Unit(
                    ordinal=ordinal,
                    batch_identity=BatchIdentity(
                        source_resource_id=resource_id,
                        institution_id=institution.institution_id,
                        business_date=current,
                    ),
                    source_alias=_SOURCE_ALIAS,
                    start_date=current,
                    end_date=current,
                    limit=None,
                )
            )
            ordinal += 1
        current += timedelta(days=1)
    return P0CampaignManifest.create(
        contract_version=_CONTRACT_VERSION,
        campaign_id=_CAMPAIGN_ID,
        timezone=_TIMEZONE,
        source_timestamp_semantics=_SOURCE_TIMESTAMP_SEMANTICS,
        institutions=institutions,
        units=tuple(units),
        created_at_utc=_CREATED_AT_UTC,
        created_by=_CREATED_BY,
    )


def _expected_batch_identities() -> tuple[BatchIdentity, ...]:
    resource_id = resolve_source_resource_id(_SOURCE_ALIAS)
    identities: list[BatchIdentity] = []
    current = _FIRST_BUSINESS_DATE
    while current <= _LAST_BUSINESS_DATE:
        identities.extend(
            BatchIdentity(resource_id, institution_id, current)
            for institution_id, _name in _INSTITUTION_VALUES
        )
        current += timedelta(days=1)
    return tuple(identities)


def _unit_mapping(unit: P0Unit) -> dict[str, object]:
    identity = unit.batch_identity
    return {
        "ordinal": unit.ordinal,
        "batch_identity": {
            "source_resource_id": identity.source_resource_id,
            "institution_id": identity.institution_id,
            "business_date": identity.business_date.isoformat(),
        },
        "source_parameters": dict(unit.source_parameters),
        "limit": unit.limit,
    }


def _parse_institution(raw: object) -> P0Institution:
    if type(raw) is not dict:
        raise TypeError("institutions must contain JSON objects")
    _require_fields(raw, _INSTITUTION_FIELDS, "institution")
    return P0Institution(
        institution_id=cast(str, raw["institution_id"]),
        name=cast(str, raw["name"]),
    )


def _parse_unit(raw: object) -> P0Unit:
    if type(raw) is not dict:
        raise TypeError("units must contain JSON objects")
    _require_fields(raw, _UNIT_FIELDS, "unit")
    batch_raw = raw["batch_identity"]
    parameters_raw = raw["source_parameters"]
    if type(batch_raw) is not dict:
        raise TypeError("batch_identity must be a JSON object")
    if type(parameters_raw) is not dict:
        raise TypeError("source_parameters must be a JSON object")
    _require_fields(batch_raw, _BATCH_FIELDS, "batch_identity")
    _require_fields(parameters_raw, _SOURCE_PARAMETER_FIELDS, "source_parameters")

    business_date = _parse_date(batch_raw["business_date"], "business_date")
    institution_id = batch_raw["institution_id"]
    source_alias = parameters_raw["source_alias"]
    _require_exact_nonempty_string("institution_id", institution_id)
    _require_exact_nonempty_string("source_alias", source_alias)
    expected_parameters = {
        "source_alias": source_alias,
        "institution_id": institution_id,
        "start_date": business_date.isoformat(),
        "end_date": business_date.isoformat(),
    }
    if parameters_raw != expected_parameters:
        raise ValueError("source_parameters must match the exact one-day batch identity")
    return P0Unit(
        ordinal=cast(int, raw["ordinal"]),
        batch_identity=BatchIdentity(
            source_resource_id=cast(str, batch_raw["source_resource_id"]),
            institution_id=institution_id,
            business_date=business_date,
        ),
        source_alias=source_alias,
        start_date=_parse_date(parameters_raw["start_date"], "start_date"),
        end_date=_parse_date(parameters_raw["end_date"], "end_date"),
        limit=cast(None, raw["limit"]),
    )


def _require_fields(raw: dict[str, object], fields: tuple[str, ...], name: str) -> None:
    if set(raw) != set(fields):
        raise ValueError(f"{name} fields must match the contract")
    if tuple(raw) != fields:
        raise ValueError(f"{name} fields must use canonical field order")


def _validate_raw_digest(raw: dict[str, object]) -> None:
    supplied = raw["manifest_sha256"]
    if not _is_sha256(supplied):
        raise ValueError("manifest_sha256 must be lowercase SHA-256")
    body = {key: value for key, value in raw.items() if key != "manifest_sha256"}
    actual = hashlib.sha256(_json_bytes(body)).hexdigest()
    if supplied != actual:
        raise ValueError("manifest_sha256 does not match the canonical manifest")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("manifest JSON contains a duplicate field")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError("manifest JSON contains a non-canonical numeric constant")


def _parse_date(value: object, field_name: str) -> date:
    if type(value) is not str:
        raise TypeError(f"{field_name} must be an ISO date string")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{field_name} must be an ISO date") from error
    if parsed.isoformat() != value:
        raise ValueError(f"{field_name} must be a canonical ISO date")
    return parsed


def _parse_utc_timestamp(value: object) -> datetime:
    if type(value) is not str:
        raise TypeError("created_at_utc must be a canonical UTC string")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as error:
        raise ValueError("created_at_utc must be canonical whole-second UTC") from error
    if _format_utc_timestamp(parsed) != value:
        raise ValueError("created_at_utc must be canonical whole-second UTC")
    return parsed


def _format_utc_timestamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_batch_identity(identity: BatchIdentity) -> None:
    _require_exact_nonempty_string("source_resource_id", identity.source_resource_id)
    _require_exact_nonempty_string("institution_id", identity.institution_id)
    if type(identity.business_date) is not date:
        raise TypeError("business_date must be an exact date")


def _require_exact_nonempty_string(field_name: str, value: object) -> None:
    if type(value) is not str:
        raise TypeError(f"{field_name} must be an exact string")
    if not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field_name} must be non-empty with no control characters")


def _is_sha256(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


P0_MANIFEST_V1: Final = build_round3_manifest()


__all__ = [
    "P0_MANIFEST_V1",
    "P0CampaignManifest",
    "P0Institution",
    "P0Unit",
    "build_round3_manifest",
]
