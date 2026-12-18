"""Pure canonical managed-node evidence; approval and readiness are separate gates.

The digest proves internal integrity, not operator approval or live node facts.
Roots are checked lexically only: this contract performs no filesystem, account,
database, clock, credential, process, or network observation.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import Any, ClassVar, Final, Self, cast

from cardbi.p0.binding import P0CapabilityBinding


_FIELDS: Final = (
    "node_identity",
    "os_identity",
    "service_account",
    "scheduler_identity",
    "cli_artifact_sha256",
    "cli_version",
    "cli_expires_at_utc",
    "raw_root",
    "staging_root",
    "temp_root",
    "root_acl_evidence_sha256",
    "database_current_user",
    "tls_identity",
    "source_account_approval_reference",
    "time_sync_evidence_sha256",
    "observed_at_utc",
    "attestation_sha256",
)
_TEXT_FIELDS: Final = (
    "node_identity",
    "os_identity",
    "service_account",
    "scheduler_identity",
    "cli_version",
    "raw_root",
    "staging_root",
    "temp_root",
    "database_current_user",
    "tls_identity",
    "source_account_approval_reference",
)
_DIGEST_FIELDS: Final = (
    "cli_artifact_sha256",
    "root_acl_evidence_sha256",
    "time_sync_evidence_sha256",
    "attestation_sha256",
)
_TIME_FIELDS: Final = ("cli_expires_at_utc", "observed_at_utc")


class ManagedNodeAttestationError(Exception):
    """Safe contract error whose message never contains supplied values."""


class ManagedNodeAttestationTypeError(ManagedNodeAttestationError, TypeError):
    """An exact runtime type is required; coercion is forbidden."""


class ManagedNodeAttestationValueError(ManagedNodeAttestationError, ValueError):
    """Evidence is malformed, noncanonical, or fails digest verification."""


@dataclass(frozen=True, slots=True)
class ManagedNodeAttestation:
    """Immutable evidence references, never credentials, DSNs, or source rows.

    Canonical JSON follows the declared field order with the digest last. Times
    are exact whole-second UTC datetimes. Expiry/freshness and the referenced
    approvals must be checked by readiness against independently approved facts.
    """

    node_identity: str
    os_identity: str
    service_account: str
    scheduler_identity: str
    cli_artifact_sha256: str
    cli_version: str
    cli_expires_at_utc: datetime
    raw_root: str = field(repr=False)
    staging_root: str = field(repr=False)
    temp_root: str = field(repr=False)
    root_acl_evidence_sha256: str
    database_current_user: str
    tls_identity: str
    source_account_approval_reference: str
    time_sync_evidence_sha256: str
    observed_at_utc: datetime
    attestation_sha256: str

    def __post_init__(self) -> None:
        self.verify_integrity()

    @classmethod
    def create(
        cls,
        *,
        node_identity: str,
        os_identity: str,
        service_account: str,
        scheduler_identity: str,
        cli_artifact_sha256: str,
        cli_version: str,
        cli_expires_at_utc: datetime,
        raw_root: str,
        staging_root: str,
        temp_root: str,
        root_acl_evidence_sha256: str,
        database_current_user: str,
        tls_identity: str,
        source_account_approval_reference: str,
        time_sync_evidence_sha256: str,
        observed_at_utc: datetime,
    ) -> Self:
        """Validate all evidence and compute its canonical SHA-256."""
        candidate = object.__new__(cls)
        values = (
            node_identity,
            os_identity,
            service_account,
            scheduler_identity,
            cli_artifact_sha256,
            cli_version,
            cli_expires_at_utc,
            raw_root,
            staging_root,
            temp_root,
            root_acl_evidence_sha256,
            database_current_user,
            tls_identity,
            source_account_approval_reference,
            time_sync_evidence_sha256,
            observed_at_utc,
            "0" * 64,
        )
        for name, value in zip(_FIELDS, values, strict=True):
            object.__setattr__(candidate, name, value)
        body = candidate.canonical_body_bytes()
        object.__setattr__(candidate, "attestation_sha256", hashlib.sha256(body).hexdigest())
        candidate.verify_integrity()
        return candidate

    @classmethod
    def from_json_bytes(cls, data: bytes) -> Self:
        """Accept only the exact canonical UTF-8 representation of this type."""
        if type(data) is not bytes:
            raise ManagedNodeAttestationTypeError("data must be exact bytes")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ManagedNodeAttestationValueError("attestation must be UTF-8") from None
        if text.startswith("\ufeff"):
            raise ManagedNodeAttestationValueError("attestation must not contain a UTF-8 BOM")
        try:
            raw = json.loads(
                text,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_json_constant,
            )
        except json.JSONDecodeError, RecursionError:
            raise ManagedNodeAttestationValueError("attestation must be valid JSON") from None
        if type(raw) is not dict:
            raise ManagedNodeAttestationValueError("attestation must be a JSON object")
        if raw.get("schema_version") == 2:
            return cast(Self, ManagedNodeAttestationV2.from_json_bytes(data))
        if set(raw) != set(_FIELDS):
            raise ManagedNodeAttestationValueError("attestation fields must match the contract")
        if tuple(raw) != _FIELDS:
            raise ManagedNodeAttestationValueError(
                "attestation fields must use canonical field order"
            )

        attestation = cls(
            node_identity=cast(str, raw["node_identity"]),
            os_identity=cast(str, raw["os_identity"]),
            service_account=cast(str, raw["service_account"]),
            scheduler_identity=cast(str, raw["scheduler_identity"]),
            cli_artifact_sha256=cast(str, raw["cli_artifact_sha256"]),
            cli_version=cast(str, raw["cli_version"]),
            cli_expires_at_utc=_parse_utc_timestamp(
                raw["cli_expires_at_utc"], "cli_expires_at_utc"
            ),
            raw_root=cast(str, raw["raw_root"]),
            staging_root=cast(str, raw["staging_root"]),
            temp_root=cast(str, raw["temp_root"]),
            root_acl_evidence_sha256=cast(str, raw["root_acl_evidence_sha256"]),
            database_current_user=cast(str, raw["database_current_user"]),
            tls_identity=cast(str, raw["tls_identity"]),
            source_account_approval_reference=cast(str, raw["source_account_approval_reference"]),
            time_sync_evidence_sha256=cast(str, raw["time_sync_evidence_sha256"]),
            observed_at_utc=_parse_utc_timestamp(raw["observed_at_utc"], "observed_at_utc"),
            attestation_sha256=cast(str, raw["attestation_sha256"]),
        )
        if attestation.to_json_bytes() != data:
            raise ManagedNodeAttestationValueError(
                "attestation must use the canonical JSON encoding"
            )
        return attestation

    def canonical_body_bytes(self) -> bytes:
        """Return validated canonical evidence bytes, excluding the digest."""
        self._validate_runtime_types()
        self._validate_roots()
        return _json_bytes(self._body_mapping())

    def to_json_bytes(self) -> bytes:
        """Serialize only an intact attestation, with its digest last."""
        self.verify_integrity()
        value = self._body_mapping()
        value["attestation_sha256"] = self.attestation_sha256
        return _json_bytes(value)

    def verify_integrity(self) -> None:
        """Revalidate types, values and digest on every call, including bypass mutations."""
        body = self.canonical_body_bytes()
        if self.attestation_sha256 != hashlib.sha256(body).hexdigest():
            raise ManagedNodeAttestationValueError("attestation_sha256 does not match the evidence")

    def _validate_runtime_types(self) -> None:
        for name in _TEXT_FIELDS:
            _require_text(name, getattr(self, name))
        for name in _DIGEST_FIELDS:
            value = getattr(self, name)
            if type(value) is not str:
                raise ManagedNodeAttestationTypeError(f"{name} must be an exact string")
            if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
                raise ManagedNodeAttestationValueError(f"{name} must be lowercase SHA-256")
        for name in _TIME_FIELDS:
            _require_utc_timestamp(name, getattr(self, name))

    def _validate_roots(self) -> None:
        roots = tuple(
            _managed_root(value) for value in (self.raw_root, self.staging_root, self.temp_root)
        )
        for index, root in enumerate(roots):
            for other in roots[index + 1 :]:
                if root == other or root in other.parents or other in root.parents:
                    raise ManagedNodeAttestationValueError(
                        "managed roots must be dedicated and disjoint"
                    )

    def _body_mapping(self) -> dict[str, object]:
        return {
            "node_identity": self.node_identity,
            "os_identity": self.os_identity,
            "service_account": self.service_account,
            "scheduler_identity": self.scheduler_identity,
            "cli_artifact_sha256": self.cli_artifact_sha256,
            "cli_version": self.cli_version,
            "cli_expires_at_utc": _format_utc_timestamp(self.cli_expires_at_utc),
            "raw_root": self.raw_root,
            "staging_root": self.staging_root,
            "temp_root": self.temp_root,
            "root_acl_evidence_sha256": self.root_acl_evidence_sha256,
            "database_current_user": self.database_current_user,
            "tls_identity": self.tls_identity,
            "source_account_approval_reference": self.source_account_approval_reference,
            "time_sync_evidence_sha256": self.time_sync_evidence_sha256,
            "observed_at_utc": _format_utc_timestamp(self.observed_at_utc),
        }


@dataclass(frozen=True, slots=True)
class ManagedNodeAttestationV2(ManagedNodeAttestation):
    """Explicit managed capability evidence; V1 remains historical evidence only."""

    capability_profile_id: str
    capability_profile_sha256: str
    profile_contract: str
    profile_root_identity_sha256: str
    profile_root_acl_sha256: str
    profile_mode: str
    binding_fields: ClassVar[tuple[str, ...]] = (
        "capability_profile_id",
        "capability_profile_sha256",
        "profile_contract",
        "profile_root_identity_sha256",
        "profile_root_acl_sha256",
        "profile_mode",
    )

    @classmethod
    def create(cls, **evidence: Any) -> Self:
        candidate = object.__new__(cls)
        expected = set(_FIELDS[:-1]) | set(cls.binding_fields)
        if set(evidence) != expected:
            raise ManagedNodeAttestationValueError("attestation fields must match V2 contract")
        for name, value in evidence.items():
            object.__setattr__(candidate, name, value)
        object.__setattr__(candidate, "attestation_sha256", "0" * 64)
        digest = hashlib.sha256(candidate.canonical_body_bytes()).hexdigest()
        object.__setattr__(candidate, "attestation_sha256", digest)
        candidate.verify_integrity()
        return candidate

    @classmethod
    def from_json_bytes(cls, data: bytes) -> Self:
        if type(data) is not bytes:
            raise ManagedNodeAttestationTypeError("data must be exact bytes")
        try:
            raw = json.loads(
                data.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_json_constant,
            )
            if (
                type(raw) is not dict
                or type(raw.get("schema_version")) is not int
                or raw["schema_version"] != 2
            ):
                raise ValueError
            raw.pop("schema_version")
            digest = raw.pop("attestation_sha256")
            for name in _TIME_FIELDS:
                raw[name] = _parse_utc_timestamp(raw[name], name)
            result = cls.create(**raw)
            if result.attestation_sha256 != digest or result.to_json_bytes() != data:
                raise ValueError
            return result
        except UnicodeError, ValueError, KeyError, RecursionError:
            raise ManagedNodeAttestationValueError("invalid canonical V2 attestation") from None

    def _validate_runtime_types(self) -> None:
        ManagedNodeAttestation._validate_runtime_types(self)
        try:
            self.binding
        except ValueError:
            raise ManagedNodeAttestationValueError(
                "unsupported managed capability binding"
            ) from None
        if len(self.cli_version) > 64:
            raise ManagedNodeAttestationValueError("CLI version exceeds audit bound")

    @property
    def binding(self) -> P0CapabilityBinding:
        return P0CapabilityBinding(**{name: getattr(self, name) for name in self.binding_fields})

    def _body_mapping(self) -> dict[str, object]:
        return {
            "schema_version": 2,
            **ManagedNodeAttestation._body_mapping(self),
            **{name: getattr(self, name) for name in self.binding_fields},
        }


def _require_text(name: str, value: object) -> None:
    if type(value) is not str:
        raise ManagedNodeAttestationTypeError(f"{name} must be an exact string")
    if not value.strip() or any(
        ord(character) < 32 or ord(character) == 127 for character in value
    ):
        raise ManagedNodeAttestationValueError(
            f"{name} must be non-empty with no control characters"
        )
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ManagedNodeAttestationValueError(f"{name} must be valid UTF-8 text") from None


def _require_utc_timestamp(name: str, value: object) -> None:
    if type(value) is not datetime:
        raise ManagedNodeAttestationTypeError(f"{name} must be an exact datetime")
    try:
        offset = value.utcoffset()
    except Exception:
        raise ManagedNodeAttestationValueError(
            f"{name} must be canonical whole-second UTC"
        ) from None
    if value.tzinfo is None or offset != timedelta(0) or value.microsecond != 0 or value.fold != 0:
        raise ManagedNodeAttestationValueError(f"{name} must be canonical whole-second UTC")


def _parse_utc_timestamp(value: object, name: str) -> datetime:
    if type(value) is not str:
        raise ManagedNodeAttestationTypeError(f"{name} must be a canonical UTC string")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ManagedNodeAttestationValueError(
            f"{name} must be canonical whole-second UTC"
        ) from None
    if _format_utc_timestamp(parsed) != value:
        raise ManagedNodeAttestationValueError(f"{name} must be canonical whole-second UTC")
    return parsed


def _format_utc_timestamp(value: datetime) -> str:
    return value.replace(tzinfo=timezone.utc).isoformat(timespec="seconds")[:-6] + "Z"


def _managed_root(value: str) -> PurePath:
    windows = PureWindowsPath(value)
    root: PurePath = windows if windows.drive or "\\" in value else PurePosixPath(value)
    if (
        not root.is_absolute()
        or root == type(root)(root.anchor)
        or any(part in {".", ".."} for part in value.replace("\\", "/").split("/"))
    ):
        raise ManagedNodeAttestationValueError("managed roots must be absolute dedicated locations")
    return root


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ManagedNodeAttestationValueError("attestation JSON contains a duplicate field")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ManagedNodeAttestationValueError(
        "attestation JSON contains a noncanonical numeric constant"
    )


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )


__all__ = [
    "ManagedNodeAttestation",
    "ManagedNodeAttestationV2",
    "ManagedNodeAttestationError",
    "ManagedNodeAttestationTypeError",
    "ManagedNodeAttestationValueError",
]
