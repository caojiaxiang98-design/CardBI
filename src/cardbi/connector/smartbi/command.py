"""Closed-registry construction of scoped SmartBI CLI argument vectors."""

from collections.abc import Mapping
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import os
import hashlib
from pathlib import Path
from typing import Final

from cardbi.connector.models import ExtractionRequest
from cardbi.connector.smartbi.capability import SmartBiProfileMode, load_capability_profile
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
from cardbi.connector.smartbi.settings import SmartBiSettings

_SOURCE_ALIAS: Final = "card_order2.v1"
_RESOURCE_ID: Final = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"
_INSTITUTION_PARAMETER: Final = "刷卡机构编号"
_START_DATE_PARAMETER: Final = "card_trade_time_s"
_END_DATE_PARAMETER: Final = "card_trade_time_e"
_ALLOWED_SOURCE_PARAMETERS: Final = frozenset(
    {"source_alias", "institution_id", "start_date", "end_date"}
)
_MAX_INSTITUTION_ID_LENGTH: Final = 128
_MAX_COMPARE_STRING_ORDINAL_UNITS: Final = 2**31 - 1


def resolve_source_resource_id(source_alias: str) -> str:
    """Resolve a safe public alias through the closed source registry."""
    if source_alias != _SOURCE_ALIAS:
        raise ValueError("source alias is not in the approved registry")
    return _RESOURCE_ID


@dataclass(frozen=True, slots=True)
class SmartBiCommandIdentity:
    """Allowlisted command identity safe for logs and operational events."""

    source_alias: str
    institution_alias: str
    start_date: str
    end_date: str


@dataclass(frozen=True, slots=True)
class SmartBiCommand:
    """An immutable argv vector plus its path- and credential-free identity."""

    argv: tuple[str, ...] = field(repr=False)
    safe_identity: SmartBiCommandIdentity


def build_card_order2_managed_command(
    request: ExtractionRequest,
    settings: SmartBiSettings,
    output_path: Path,
    profile_binding: ExistingCliProfileBinding,
) -> SmartBiCommand:
    """Build ``business-view-query-v1`` with ``explicit-limit-zero-v1``.

    The caller holds the existing profile through launch; the runner receives its
    home through the sanitized environment, never through command arguments.
    Output reservation and executable holding remain the caller's responsibility.
    """
    return _build_bound_command(
        request,
        settings,
        output_path,
        profile_binding,
        mode=SmartBiProfileMode.MANAGED_SERVICE,
        limit=0,
    )


def build_card_order2_probe_command(
    request: ExtractionRequest,
    settings: SmartBiSettings,
    output_path: Path,
    profile_binding: ExistingCliProfileBinding,
    *,
    limit: int,
) -> SmartBiCommand:
    """Build one explicit personal-nonformal query with a bounded positive limit."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("SMARTBI_PROBE_LIMIT_INVALID")
    return _build_bound_command(
        request,
        settings,
        output_path,
        profile_binding,
        mode=SmartBiProfileMode.PERSONAL_NONFORMAL,
        limit=limit,
    )


def _build_bound_command(
    request: ExtractionRequest,
    settings: SmartBiSettings,
    output_path: Path,
    profile_binding: ExistingCliProfileBinding,
    *,
    mode: SmartBiProfileMode,
    limit: int,
) -> SmartBiCommand:
    # Capability JSON authorizes these known semantics; it never supplies argv.
    # Translate dependency errors here so even file-open failures hide paths.
    try:
        if not isinstance(request, ExtractionRequest) or not isinstance(settings, SmartBiSettings):
            raise ValueError("invalid command inputs")
        if not isinstance(profile_binding, ExistingCliProfileBinding):
            raise ValueError("invalid profile binding")
        if settings.profile_mode is not mode or profile_binding.mode is not mode:
            raise ValueError("invalid profile mode")
        account_key = profile_binding.account_key
        if (
            type(account_key) is not str
            or not 1 <= len(account_key) <= 128
            or not account_key.isascii()
            or not account_key[0].isalnum()
            or not all(c.isalnum() or c in "._-" for c in account_key)
            or settings.account_key != account_key
        ):
            raise ValueError("invalid account binding")
        capability = load_capability_profile(
            settings.capability_profile_path, settings.capability_profile_sha256
        )
        if (
            capability.command_contract != "business-view-query-v1"
            or capability.full_export_contract != "explicit-limit-zero-v1"
            or capability.profile_contract != "cli-existing-encrypted-profile-v1"
        ):
            raise ValueError("unsupported command contract")
        profile_binding.assert_identity()
        _require_managed_path("output_path", output_path, settings.staging_root)
        if output_path.resolve(strict=False) == settings.staging_root.resolve(strict=False):
            raise ValueError("output must be a file below staging")
        identity = request.batch_identity
        if identity.source_resource_id != _RESOURCE_ID:
            raise ValueError("unapproved resource")
        _validate_institution_id(identity.institution_id)
        if not identity.institution_id[0].isalnum():
            raise ValueError("invalid institution")
        business_date = identity.business_date.isoformat()
        if request.source_parameters.keys() != _ALLOWED_SOURCE_PARAMETERS:
            raise ValueError("invalid source controls")
        _validate_source_parameters(
            request.source_parameters,
            institution_id=identity.institution_id,
            business_date=business_date,
        )
    except OSError, TypeError, ValueError, OverflowError, MemoryError, ctypes.ArgumentError:
        raise ValueError("SMARTBI_COMMAND_CONTRACT_INVALID") from None

    return SmartBiCommand(
        argv=(
            str(settings.executable),
            "businessView",
            "query",
            "--id",
            _RESOURCE_ID,
            "--param",
            f"{_INSTITUTION_PARAMETER}={identity.institution_id}",
            "--param",
            f"{_START_DATE_PARAMETER}={business_date}",
            "--param",
            f"{_END_DATE_PARAMETER}={business_date}",
            "--output",
            str(output_path),
            "--account-key",
            account_key,
            "--limit",
            str(limit),
        ),
        safe_identity=SmartBiCommandIdentity(
            source_alias=_SOURCE_ALIAS,
            institution_alias="institution."
            + hashlib.blake2s(identity.institution_id.encode("utf-8"), digest_size=8).hexdigest(),
            start_date=business_date,
            end_date=business_date,
        ),
    )


def build_card_order2_command(
    request: ExtractionRequest,
    settings: SmartBiSettings,
    output_path: Path,
    cli_home: Path,
) -> SmartBiCommand:
    """Build one exact-institution, exact-day legacy ``smartbiaic`` query.

    ``cli_home`` is validated here but deliberately omitted from argv because the
    legacy CLI has no config-path option. The process runner must inject this
    isolated directory through its sanitized subprocess environment.
    """
    if not isinstance(request, ExtractionRequest):
        raise TypeError("request must be an ExtractionRequest")
    if not isinstance(settings, SmartBiSettings):
        raise TypeError("settings must be SmartBiSettings")
    _require_managed_path("output_path", output_path, settings.staging_root)
    _require_managed_path("cli_home", cli_home, settings.temp_root)

    identity = request.batch_identity
    if identity.source_resource_id != _RESOURCE_ID:
        raise ValueError("source resource is not in the approved registry")
    _validate_institution_id(identity.institution_id)
    business_date = identity.business_date.isoformat()
    _validate_source_parameters(
        request.source_parameters,
        institution_id=identity.institution_id,
        business_date=business_date,
    )

    safe_identity = SmartBiCommandIdentity(
        source_alias=_SOURCE_ALIAS,
        institution_alias=identity.institution_id,
        start_date=business_date,
        end_date=business_date,
    )
    return SmartBiCommand(
        argv=(
            str(settings.executable),
            "businessView",
            "query",
            "--id",
            _RESOURCE_ID,
            "--param",
            f"{_INSTITUTION_PARAMETER}={identity.institution_id}",
            "--param",
            f"{_START_DATE_PARAMETER}={business_date}",
            "--param",
            f"{_END_DATE_PARAMETER}={business_date}",
            "--output",
            str(output_path),
        ),
        safe_identity=safe_identity,
    )


def _validate_source_parameters(
    parameters: Mapping[str, str], *, institution_id: str, business_date: str
) -> None:
    unknown = parameters.keys() - _ALLOWED_SOURCE_PARAMETERS
    if unknown:
        raise ValueError("source parameters contain unsupported controls")
    if parameters.get("source_alias") != _SOURCE_ALIAS:
        raise ValueError("source alias is not in the approved registry")
    expected_controls = {
        "institution_id": institution_id,
        "start_date": business_date,
        "end_date": business_date,
    }
    for name, expected in expected_controls.items():
        supplied = parameters.get(name)
        if supplied is not None and supplied != expected:
            raise ValueError(f"{name} does not match the batch identity")


def _validate_institution_id(value: str) -> None:
    if len(value) > _MAX_INSTITUTION_ID_LENGTH or not value:
        raise ValueError("institution_id has an invalid length")
    if not all(character.isalnum() or character in {"-", "_", "."} for character in value):
        raise ValueError("institution_id contains unsupported characters")


def _same_lexical_path_component(left: str, right: str) -> bool:
    if os.name != "nt":
        return left == right
    compare = ctypes.WinDLL("kernel32", use_last_error=True).CompareStringOrdinal
    compare.argtypes = (
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.BOOL,
    )
    compare.restype = ctypes.c_int
    left_units = len(left.encode("utf-16-le", errors="surrogatepass")) // 2
    right_units = len(right.encode("utf-16-le", errors="surrogatepass")) // 2
    if not (
        1 <= left_units <= _MAX_COMPARE_STRING_ORDINAL_UNITS
        and 1 <= right_units <= _MAX_COMPARE_STRING_ORDINAL_UNITS
    ):
        raise OSError("Windows ordinal path comparison failed")
    result = int(compare(left, left_units, right, right_units, True))
    if result == 0:
        raise OSError("Windows ordinal path comparison failed")
    return result == 2


def _require_managed_path(field_name: str, value: object, managed_root: Path) -> None:
    if not isinstance(value, Path):
        raise TypeError(f"{field_name} must be a Path")
    rendered = str(value)
    if not value.is_absolute() or not managed_root.is_absolute():
        raise ValueError(f"{field_name} must be absolute")
    if any(ord(character) < 32 or ord(character) == 127 for character in rendered):
        raise ValueError(f"{field_name} contains control characters")
    if any(
        _same_lexical_path_component(part, forbidden)
        for part in value.parts
        for forbidden in (".smartbi", ".smartbiaic")
    ):
        raise ValueError(f"{field_name} must not use a personal SmartBI profile")
    value_anchor = value.anchor
    root_anchor = managed_root.anchor
    if (
        value_anchor.startswith(("\\\\", "//"))
        or root_anchor.startswith(("\\\\", "//"))
        or not _same_lexical_path_component(value_anchor, root_anchor)
        or ".." in value.parts
        or ".." in managed_root.parts
    ):
        raise ValueError(f"{field_name} must be under its managed root")
    if len(value.parts) <= len(managed_root.parts) or not all(
        _same_lexical_path_component(candidate, root)
        for candidate, root in zip(value.parts, managed_root.parts, strict=False)
    ):
        raise ValueError(f"{field_name} must be under its managed root")
    resolved_value = value.resolve(strict=False)
    resolved_root = managed_root.resolve(strict=False)
    try:
        resolved_value.relative_to(resolved_root)
    except ValueError:
        raise ValueError(f"{field_name} must be under its managed root") from None
