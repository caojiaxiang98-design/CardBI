import ctypes
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import date
import json
from pathlib import Path
from typing import Any, cast

import pytest

from cardbi.connector.models import ExtractionRequest
from cardbi.connector.smartbi import command as command_module
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile, SmartBiProfileMode
from cardbi.connector.smartbi.command import (
    SmartBiCommand,
    build_card_order2_command,
    resolve_source_resource_id,
)
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
from cardbi.contracts import BatchIdentity


RESOURCE_ID = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"


def test_source_alias_registry_resolves_only_the_approved_alias() -> None:
    assert resolve_source_resource_id("card_order2.v1") == RESOURCE_ID
    with pytest.raises(ValueError, match="source alias is not in the approved registry"):
        resolve_source_resource_id(RESOURCE_ID)


CONTRACT_PATH = (
    Path(__file__).parents[3] / "fixtures" / "smartbiaic" / "card_order2_command_contract.json"
)


def _contract() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(CONTRACT_PATH.read_text(encoding="utf-8")))


def _settings() -> SmartBiSettings:
    return SmartBiSettings(
        executable=Path(r"D:\CardBI\bin\smartbiaic.exe"),
        raw_root=Path(r"D:\CardBI\raw\archive"),
        staging_root=Path(r"D:\CardBI\raw\staging"),
        temp_root=Path(r"D:\CardBI\tmp\smartbi"),
        node_id="collector-01",
        timeout_seconds=300,
        max_attempts=3,
        lease_seconds=900,
    )


def _request(
    *,
    institution_id: str = "00101590000109",
    source_resource_id: str = RESOURCE_ID,
    source_parameters: dict[str, str] | None = None,
) -> ExtractionRequest:
    return ExtractionRequest(
        batch_identity=BatchIdentity(
            source_resource_id=source_resource_id,
            institution_id=institution_id,
            business_date=date(2026, 8, 1),
        ),
        run_id="synthetic-run-01",
        attempt=1,
        source_parameters={
            "source_alias": "card_order2.v1",
            "institution_id": institution_id,
            "start_date": "2026-08-01",
            "end_date": "2026-08-01",
        }
        if source_parameters is None
        else source_parameters,
    )


def test_builds_exact_single_institution_one_day_argv() -> None:
    contract = _contract()
    output_path = Path(r"D:\CardBI\raw\staging\attempt\source.csv")
    cli_home = Path(r"D:\CardBI\tmp\smartbi\attempt-home")

    command = build_card_order2_command(_request(), _settings(), output_path, cli_home)

    assert isinstance(command, SmartBiCommand)
    assert command.argv == (
        r"D:\CardBI\bin\smartbiaic.exe",
        *contract["command_family"],
        contract["options"]["resource_id"],
        contract["resource_id"],
        contract["options"]["parameter"],
        f"{contract['parameters']['institution']}=00101590000109",
        contract["options"]["parameter"],
        f"{contract['parameters']['start_date']}=2026-08-01",
        contract["options"]["parameter"],
        f"{contract['parameters']['end_date']}=2026-08-01",
        contract["options"]["output"],
        str(output_path),
    )
    assert isinstance(command.argv, tuple)
    assert not set(contract["forbidden_options"]) & set(command.argv)
    assert str(cli_home) not in command.argv
    assert all(
        "," not in value
        for value in command.argv
        if value.startswith(f"{contract['parameters']['institution']}=")
    )
    assert command.safe_identity.source_alias == "card_order2.v1"
    assert command.safe_identity.institution_alias == "00101590000109"
    assert command.safe_identity.start_date == "2026-08-01"
    assert command.safe_identity.end_date == "2026-08-01"
    safe_text = repr(command.safe_identity)
    assert str(_settings().executable) not in safe_text
    assert str(output_path) not in safe_text
    assert str(cli_home) not in safe_text
    assert repr(command.argv) not in safe_text
    with pytest.raises(FrozenInstanceError):
        command.argv = ()  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        command.safe_identity.source_alias = "changed"  # type: ignore[misc]


def test_command_contains_no_credentials_and_is_direct_subprocess_compatible() -> None:
    command = build_card_order2_command(
        _request(),
        _settings(),
        Path(r"D:\CardBI\raw\staging\source.csv"),
        Path(r"D:\CardBI\tmp\smartbi\isolated"),
    )

    joined = "\0".join(command.argv).casefold()
    assert "username" not in joined
    assert "password" not in joined
    assert "account-key" not in joined
    assert all(isinstance(argument, str) for argument in command.argv)
    assert not any(argument in {"|", ">", "<", "&", ";"} for argument in command.argv)


def test_cli_home_is_validated_for_environment_injection_not_added_to_argv() -> None:
    cli_home = Path(r"D:\CardBI\tmp\smartbi\isolated")

    command = build_card_order2_command(
        _request(),
        _settings(),
        Path(r"D:\CardBI\raw\staging\source.csv"),
        cli_home,
    )

    assert str(cli_home) not in command.argv
    assert "--cli-home" not in command.argv


@pytest.mark.parametrize(
    "source_parameters",
    [
        {},
        {"source_alias": "card_order2.v1", "unknown": "value"},
        {"source_alias": "card_order2.v2"},
        {"source_alias": "card_order2.v1", "institution_id": "other"},
        {"source_alias": "card_order2.v1", "start_date": "2026-07-31"},
        {"source_alias": "card_order2.v1", "end_date": "2026-08-02"},
    ],
)
def test_rejects_unapproved_or_mismatched_source_controls(
    source_parameters: dict[str, str],
) -> None:
    with pytest.raises(ValueError):
        build_card_order2_command(
            _request(source_parameters=source_parameters),
            _settings(),
            Path(r"D:\CardBI\raw\staging\source.csv"),
            Path(r"D:\CardBI\tmp\smartbi\isolated"),
        )


@pytest.mark.parametrize(
    "institution_id",
    [
        " leading-space",
        "trailing-space ",
        'quoted"id',
        "pipe|id",
        "redirect>id",
        "line\nbreak",
        "wild*card",
        r"C:relative",
        "x" * 129,
    ],
)
def test_rejects_hostile_institution_controls(institution_id: str) -> None:
    with pytest.raises(ValueError):
        build_card_order2_command(
            _request(institution_id=institution_id),
            _settings(),
            Path(r"D:\CardBI\raw\staging\source.csv"),
            Path(r"D:\CardBI\tmp\smartbi\isolated"),
        )


@pytest.mark.parametrize("institution_id", ["00101590000109", "机构甲-01", "AUB_01"])
def test_preserves_valid_string_ids_as_single_argv_elements(institution_id: str) -> None:
    command = build_card_order2_command(
        _request(institution_id=institution_id),
        _settings(),
        Path(r"D:\CardBI\raw\staging\source.csv"),
        Path(r"D:\CardBI\tmp\smartbi\isolated"),
    )

    parameter = _contract()["parameters"]["institution"]
    assert f"{parameter}={institution_id}" in command.argv


@pytest.mark.parametrize(
    ("output_path", "cli_home"),
    [
        (Path(r"relative\source.csv"), Path(r"D:\CardBI\tmp\smartbi\isolated")),
        (Path(r"D:\CardBI\raw\staging\source.csv"), Path(r"relative\isolated")),
        (
            Path("D:\\CardBI\\raw\\staging\\line\nbreak.csv"),
            Path(r"D:\CardBI\tmp\smartbi\isolated"),
        ),
    ],
)
def test_rejects_nonabsolute_or_control_character_paths(output_path: Path, cli_home: Path) -> None:
    with pytest.raises(ValueError):
        build_card_order2_command(_request(), _settings(), output_path, cli_home)


@pytest.mark.parametrize(
    ("output_path", "cli_home"),
    [
        (
            Path(r"D:\CardBI\raw\outside\source.csv"),
            Path(r"D:\CardBI\tmp\smartbi\isolated"),
        ),
        (
            Path(r"D:\CardBI\raw\staging\source.csv"),
            Path(r"D:\CardBI\tmp\outside"),
        ),
        (
            Path(r"D:\CardBI\raw\staging\..\outside\source.csv"),
            Path(r"D:\CardBI\tmp\smartbi\isolated"),
        ),
        (
            Path(r"D:\CardBI\raw\staging\.smartbi\source.csv"),
            Path(r"D:\CardBI\tmp\smartbi\isolated"),
        ),
        (
            Path(r"D:\CardBI\raw\staging\source.csv"),
            Path(r"D:\CardBI\tmp\smartbi") / (".smartbi" + "aic") / "isolated",
        ),
    ],
)
def test_rejects_paths_outside_managed_roots_or_in_personal_profile_segments(
    output_path: Path, cli_home: Path
) -> None:
    with pytest.raises(ValueError):
        build_card_order2_command(_request(), _settings(), output_path, cli_home)


def test_rejects_resource_id_outside_closed_registry() -> None:
    with pytest.raises(ValueError):
        build_card_order2_command(
            _request(source_resource_id="card_order2.v1"),
            _settings(),
            Path(r"D:\CardBI\raw\staging\source.csv"),
            Path(r"D:\CardBI\tmp\smartbi\isolated"),
        )


@pytest.fixture
def bound_settings(tmp_path: Path) -> SmartBiSettings:
    profile = SmartBiCliCapabilityProfile(
        1,
        "smartbi-native-query-v1",
        "business-view-query-v1",
        "native-ok-data-meta-v1",
        "explicit-limit-zero-v1",
        "exact-card-order2-header-detect-v1",
        "cli-existing-encrypted-profile-v1",
    )
    capability_path = tmp_path / "capability.json"
    capability_path.write_bytes(profile.canonical_bytes())
    profile_root = tmp_path / "provisioned"
    (profile_root / ".smartbiaic").mkdir(parents=True)
    (profile_root / ".smartbiaic" / "config.json").write_bytes(b"synthetic opaque fixture")
    return replace(
        _settings(),
        executable=tmp_path / "synthetic.exe",
        raw_root=tmp_path / "raw",
        staging_root=tmp_path / "staging",
        temp_root=tmp_path / "temp",
        profile_root=profile_root,
        capability_profile_path=capability_path,
        capability_profile_sha256=profile.sha256,
        account_key="synthetic-account",
    )


def _binding(settings: SmartBiSettings) -> ExistingCliProfileBinding:
    return ExistingCliProfileBinding(
        settings.profile_root,
        settings.account_key,
        settings.profile_mode,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _path: True,
    )


def _build(
    settings: SmartBiSettings,
    *,
    probe: bool = False,
    limit: object = 1,
    request: ExtractionRequest | None = None,
    binding: ExistingCliProfileBinding | None = None,
    output: Path | None = None,
) -> SmartBiCommand:
    name = "build_card_order2_probe_command" if probe else "build_card_order2_managed_command"
    builder = getattr(command_module, name, None)
    assert callable(builder), f"missing closed builder: {name}"
    bound = binding or _binding(settings)
    with bound.hold():
        arguments = (
            request or _request(),
            settings,
            output or settings.staging_root / "source.csv",
            bound,
        )
        result = builder(*arguments, limit=limit) if probe else builder(*arguments)
        assert isinstance(result, SmartBiCommand)
        return result


def test_managed_builder_emits_explicit_full_export(bound_settings: SmartBiSettings) -> None:
    command = _build(bound_settings)
    assert command.argv == (
        str(bound_settings.executable),
        "businessView",
        "query",
        "--id",
        RESOURCE_ID,
        "--param",
        "刷卡机构编号=00101590000109",
        "--param",
        "card_trade_time_s=2026-08-01",
        "--param",
        "card_trade_time_e=2026-08-01",
        "--output",
        str(bound_settings.staging_root / "source.csv"),
        "--account-key",
        "synthetic-account",
        "--limit",
        "0",
    )
    assert command.argv.count("--param") == 3
    assert command.argv.count("--id") == command.argv.count("--output") == 1
    assert command.argv.count("--account-key") == command.argv.count("--limit") == 1


def test_managed_builder_has_no_limit_override(bound_settings: SmartBiSettings) -> None:
    builder = getattr(command_module, "build_card_order2_managed_command", None)
    assert callable(builder)
    binding = _binding(bound_settings)
    with binding.hold(), pytest.raises(TypeError):
        builder(
            _request(), bound_settings, bound_settings.staging_root / "source.csv", binding, limit=1
        )


@pytest.mark.parametrize("limit", [1, 17, 1000])
def test_probe_has_exact_positive_limit(bound_settings: SmartBiSettings, limit: int) -> None:
    settings = replace(bound_settings, profile_mode=SmartBiProfileMode.PERSONAL_NONFORMAL)
    command = _build(settings, probe=True, limit=limit)
    assert command.argv == (
        str(settings.executable),
        "businessView",
        "query",
        "--id",
        RESOURCE_ID,
        "--param",
        "刷卡机构编号=00101590000109",
        "--param",
        "card_trade_time_s=2026-08-01",
        "--param",
        "card_trade_time_e=2026-08-01",
        "--output",
        str(settings.staging_root / "source.csv"),
        "--account-key",
        "synthetic-account",
        "--limit",
        str(limit),
    )


@pytest.mark.parametrize("limit", [0, -1, 1001, True, 1.0, "1", None])
def test_probe_rejects_unbounded_or_coerced_limits(
    bound_settings: SmartBiSettings, limit: object
) -> None:
    settings = replace(bound_settings, profile_mode=SmartBiProfileMode.PERSONAL_NONFORMAL)
    with pytest.raises(ValueError):
        _build(settings, probe=True, limit=limit)


@pytest.mark.parametrize("probe", [False, True])
def test_builders_reject_wrong_profile_mode(bound_settings: SmartBiSettings, probe: bool) -> None:
    mode = SmartBiProfileMode.MANAGED_SERVICE if probe else SmartBiProfileMode.PERSONAL_NONFORMAL
    with pytest.raises(ValueError):
        _build(replace(bound_settings, profile_mode=mode), probe=probe)


@pytest.mark.parametrize("change", ["mode", "account"])
def test_binding_must_match_settings(bound_settings: SmartBiSettings, change: str) -> None:
    altered = (
        replace(bound_settings, profile_mode=SmartBiProfileMode.PERSONAL_NONFORMAL)
        if change == "mode"
        else replace(bound_settings, account_key="another-synthetic")
    )
    with pytest.raises(ValueError):
        _build(bound_settings, binding=_binding(altered))


@pytest.mark.parametrize("probe", [False, True])
def test_binding_must_be_held(bound_settings: SmartBiSettings, probe: bool) -> None:
    settings = replace(
        bound_settings,
        profile_mode=(
            SmartBiProfileMode.PERSONAL_NONFORMAL if probe else SmartBiProfileMode.MANAGED_SERVICE
        ),
    )
    name = "build_card_order2_probe_command" if probe else "build_card_order2_managed_command"
    builder = getattr(command_module, name, None)
    assert callable(builder)
    with pytest.raises(ValueError):
        args = (_request(), settings, settings.staging_root / "source.csv", _binding(settings))
        builder(*args, limit=1) if probe else builder(*args)


@pytest.mark.parametrize(
    "field,value",
    [
        ("commandContract", "omit-output-v1"),
        ("commandContract", "duplicate-parameters-v1"),
        ("commandContract", "reorder-parameters-v1"),
        ("commandContract", "businessView query --password hostile"),
        ("fullExportContract", "preview-default-v1"),
        ("fullExportContract", "positive-limit-v1"),
        ("fullExportContract", "--limit 0"),
        ("profileContract", "personal-fallback-v1"),
    ],
)
@pytest.mark.parametrize("probe", [False, True])
def test_unknown_contracts_cannot_supply_command_fragments(
    bound_settings: SmartBiSettings, field: str, value: str, probe: bool
) -> None:
    path = bound_settings.capability_profile_path
    payload = json.loads(path.read_bytes())
    payload[field] = value
    path.write_text(json.dumps(payload), encoding="utf-8")
    settings = replace(
        bound_settings,
        profile_mode=(
            SmartBiProfileMode.PERSONAL_NONFORMAL if probe else SmartBiProfileMode.MANAGED_SERVICE
        ),
    )
    with pytest.raises(ValueError) as error:
        _build(settings, probe=probe)
    assert value not in str(error.value)
    assert str(path) not in str(error.value)
    assert error.value.__cause__ is None


@pytest.mark.parametrize("probe", [False, True])
def test_capability_digest_drift_is_rejected(bound_settings: SmartBiSettings, probe: bool) -> None:
    settings = replace(
        bound_settings,
        capability_profile_sha256="0" * 64,
        profile_mode=(
            SmartBiProfileMode.PERSONAL_NONFORMAL if probe else SmartBiProfileMode.MANAGED_SERVICE
        ),
    )
    with pytest.raises(ValueError):
        _build(settings, probe=probe)


@pytest.mark.parametrize(
    "field,value",
    [
        ("institution_id", "another"),
        ("start_date", "2026-07-31"),
        ("end_date", "2026-08-02"),
        ("start_date", "20260801"),
        ("end_date", "2026-08-01T00:00:00"),
        ("limit", "1"),
        ("limit", "0"),
        ("output", "hostile"),
        ("account_key", "hostile"),
        ("parameters", "duplicate"),
    ],
)
@pytest.mark.parametrize("probe", [False, True])
def test_new_builders_reject_request_overrides(
    bound_settings: SmartBiSettings, field: str, value: str, probe: bool
) -> None:
    parameters = dict(_request().source_parameters)
    parameters[field] = value
    settings = replace(
        bound_settings,
        profile_mode=(
            SmartBiProfileMode.PERSONAL_NONFORMAL if probe else SmartBiProfileMode.MANAGED_SERVICE
        ),
    )
    with pytest.raises(ValueError):
        _build(settings, probe=probe, request=_request(source_parameters=parameters))


@pytest.mark.parametrize("field", ["source_alias", "institution_id", "start_date", "end_date"])
def test_new_builder_rejects_omitted_controls(bound_settings: SmartBiSettings, field: str) -> None:
    parameters = dict(_request().source_parameters)
    del parameters[field]
    with pytest.raises(ValueError):
        _build(bound_settings, request=_request(source_parameters=parameters))


@pytest.mark.parametrize("institution_id", ["--limit", "-option", "a;b", "x\ny", "x" * 129])
def test_new_builder_rejects_hostile_institution_ids(
    bound_settings: SmartBiSettings, institution_id: str
) -> None:
    with pytest.raises(ValueError):
        _build(bound_settings, request=_request(institution_id=institution_id))


@pytest.mark.parametrize("resource_id", ["--id", "hostile|id", "unknown-view"])
def test_new_builder_rejects_unapproved_resource_ids(
    bound_settings: SmartBiSettings, resource_id: str
) -> None:
    with pytest.raises(ValueError):
        _build(bound_settings, request=_request(source_resource_id=resource_id))


@pytest.mark.parametrize("account_key", ["", "--limit", "x y", "x;y", "x\ny", "x" * 129])
def test_hostile_settings_account_cannot_override_binding(
    bound_settings: SmartBiSettings, account_key: str
) -> None:
    with pytest.raises(ValueError) as error:
        _build(replace(bound_settings, account_key=account_key), binding=_binding(bound_settings))
    assert str(bound_settings.profile_root) not in str(error.value)


def test_command_repr_and_safe_identity_hide_sensitive_controls(
    bound_settings: SmartBiSettings,
) -> None:
    command = _build(bound_settings)
    safe_text = repr(command) + json.dumps(asdict(command.safe_identity))
    for forbidden in (
        bound_settings.account_key,
        _request().batch_identity.institution_id,
        str(bound_settings.profile_root),
        str(bound_settings.executable),
        str(bound_settings.staging_root),
        repr(command.argv),
        "--account-key",
        "--output",
    ):
        assert forbidden not in safe_text


def test_future_version_does_not_change_command(bound_settings: SmartBiSettings) -> None:
    assert (
        _build(bound_settings).argv
        == _build(replace(bound_settings, approved_tool_version="future-unrecognized-release")).argv
    )


@pytest.mark.parametrize(
    "output_kind", ["relative", "outside", "different_drive", "unc", "device", "root", "control"]
)
def test_new_builder_rejects_unsafe_outputs(
    bound_settings: SmartBiSettings, output_kind: str
) -> None:
    outputs = {
        "relative": Path("source.csv"),
        "outside": bound_settings.raw_root / "source.csv",
        "different_drive": Path(r"C:\outside\source.csv"),
        "unc": Path(r"\\server\share\source.csv"),
        "device": Path(r"\\?\D:\CardBI\raw\staging\source.csv"),
        "root": bound_settings.staging_root,
        "control": bound_settings.staging_root / "line\nbreak.csv",
    }
    with pytest.raises(ValueError) as error:
        _build(bound_settings, output=outputs[output_kind])
    assert str(error.value) == "SMARTBI_COMMAND_CONTRACT_INVALID"
    assert str(outputs[output_kind]) not in str(error.value)


@pytest.mark.parametrize(
    "untrusted_path",
    [
        Path(r"\\server\share\source.csv"),
        Path(r"\\?\UNC\server\share\source.csv"),
        Path(r"\\?\D:\CardBI\raw\staging\source.csv"),
        Path(r"\\.\PIPE\cardbi-source"),
        Path(r"C:\outside\source.csv"),
        Path(r"D:\CardBI\raw\outside\source.csv"),
        Path(r"D:\CardBI\raw\staging\..\outside\source.csv"),
        Path(r"D:\CardBI\raw\staging"),
    ],
)
def test_obvious_untrusted_paths_fail_before_filesystem_resolution(
    monkeypatch: pytest.MonkeyPatch, untrusted_path: Path
) -> None:
    calls: list[str] = []

    def forbidden_lookup(*_args: object, **_kwargs: object) -> None:
        calls.append("filesystem")
        raise AssertionError("untrusted path reached filesystem resolution")

    monkeypatch.setattr(Path, "resolve", forbidden_lookup)
    monkeypatch.setattr(Path, "stat", forbidden_lookup)
    monkeypatch.setattr(Path, "lstat", forbidden_lookup)

    with pytest.raises(ValueError) as error:
        command_module._require_managed_path(
            "output_path", untrusted_path, Path(r"D:\CardBI\raw\staging")
        )

    assert calls == []
    assert str(untrusted_path) not in str(error.value)


def test_unicode_casefold_sibling_fails_before_filesystem_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed_root = Path(r"D:\CardBI\raw\straße")
    untrusted_path = Path(r"D:\CardBI\raw\strasse\source.csv")
    calls: list[str] = []

    def forbidden_lookup(*_args: object, **_kwargs: object) -> None:
        calls.append("filesystem")
        raise AssertionError("untrusted path reached filesystem resolution")

    monkeypatch.setattr(Path, "resolve", forbidden_lookup)
    monkeypatch.setattr(Path, "stat", forbidden_lookup)
    monkeypatch.setattr(Path, "lstat", forbidden_lookup)

    with pytest.raises(ValueError) as error:
        command_module._require_managed_path("output_path", untrusted_path, managed_root)

    assert calls == []
    assert str(error.value) == "output_path must be under its managed root"
    assert str(untrusted_path) not in str(error.value)


@pytest.mark.parametrize(
    ("managed_component", "sibling_component"),
    [
        ("😀a", "😀b"),
        ("😀\ud800a", "😀\ud800b"),
    ],
    ids=["supplementary", "supplementary-and-unpaired-surrogate"],
)
def test_supplementary_unicode_sibling_fails_before_filesystem_resolution(
    monkeypatch: pytest.MonkeyPatch,
    managed_component: str,
    sibling_component: str,
) -> None:
    managed_root = Path(r"D:\CardBI\raw") / managed_component
    untrusted_path = Path(r"D:\CardBI\raw") / sibling_component / "source.csv"
    calls: list[str] = []

    def forbidden_lookup(*_args: object, **_kwargs: object) -> None:
        calls.append("filesystem")
        raise AssertionError("untrusted path reached filesystem resolution")

    monkeypatch.setattr(Path, "resolve", forbidden_lookup)
    monkeypatch.setattr(Path, "stat", forbidden_lookup)
    monkeypatch.setattr(Path, "lstat", forbidden_lookup)

    with pytest.raises(ValueError) as error:
        command_module._require_managed_path("output_path", untrusted_path, managed_root)

    assert calls == []
    assert str(error.value) == "output_path must be under its managed root"
    assert sibling_component not in str(error.value)


def test_supplementary_unicode_descendant_accepts_ascii_case_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed_root = Path("D:/CARDBI/RAW/😀a")
    output_path = Path("d:/cardbi/raw/😀a/Attempt/source.csv")
    resolved: list[Path] = []

    def record_resolution(path: Path, *, strict: bool = False) -> Path:
        assert strict is False
        resolved.append(path)
        return path

    monkeypatch.setattr(Path, "resolve", record_resolution)

    command_module._require_managed_path("output_path", output_path, managed_root)

    assert resolved == [output_path, managed_root]


class _CompareStringOrdinalDouble:
    argtypes: object = None
    restype: object = None

    def __init__(self, result: int = 1, failure: Exception | None = None) -> None:
        self.result = result
        self.failure = failure
        self.calls: list[tuple[object, ...]] = []

    def __call__(self, *args: object) -> int:
        self.calls.append(args)
        if self.failure is not None:
            raise self.failure
        return self.result


class _Kernel32Double:
    def __init__(self, compare: _CompareStringOrdinalDouble) -> None:
        self.CompareStringOrdinal = compare


class _CtypesDouble:
    ArgumentError = ctypes.ArgumentError
    c_int = ctypes.c_int

    def __init__(self, compare: _CompareStringOrdinalDouble) -> None:
        self._kernel = _Kernel32Double(compare)

    def WinDLL(self, *_args: object, **_kwargs: object) -> _Kernel32Double:
        return self._kernel


@pytest.mark.parametrize(
    "encoded_length",
    [0, -2, 2**32, 2**33],
    ids=["zero", "negative", "above-signed-int", "wraps-to-zero"],
)
def test_invalid_utf16_unit_counts_fail_before_native_or_filesystem_lookup(
    monkeypatch: pytest.MonkeyPatch,
    encoded_length: int,
) -> None:
    managed_root = Path(r"D:\CardBI\raw\sensitive-length-root")
    output_path = managed_root / "source.csv"
    native = _CompareStringOrdinalDouble(
        failure=AssertionError("invalid count reached native comparison")
    )
    native_calls = native.calls
    filesystem_calls: list[str] = []
    real_len = len

    def synthetic_length(value: object) -> int:
        if isinstance(value, bytes):
            return encoded_length
        return real_len(cast(Any, value))

    def forbidden_lookup(*_args: object, **_kwargs: object) -> None:
        filesystem_calls.append("filesystem")
        raise AssertionError("invalid count reached filesystem lookup")

    monkeypatch.setattr(command_module, "len", synthetic_length, raising=False)
    monkeypatch.setattr(command_module, "ctypes", _CtypesDouble(native))
    monkeypatch.setattr(Path, "resolve", forbidden_lookup)
    monkeypatch.setattr(Path, "stat", forbidden_lookup)
    monkeypatch.setattr(Path, "lstat", forbidden_lookup)

    with pytest.raises(OSError) as error:
        command_module._require_managed_path("output_path", output_path, managed_root)

    assert native_calls == []
    assert filesystem_calls == []
    assert str(error.value) == "Windows ordinal path comparison failed"
    assert "sensitive-length-root" not in str(error.value)


def test_signed_int_max_utf16_unit_count_reaches_native_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    max_units = 2**31 - 1
    native = _CompareStringOrdinalDouble(result=1)
    real_len = len

    def maximum_length(value: object) -> int:
        if isinstance(value, bytes):
            return max_units * 2
        return real_len(cast(Any, value))

    monkeypatch.setattr(command_module, "len", maximum_length, raising=False)
    monkeypatch.setattr(command_module, "ctypes", _CtypesDouble(native))

    assert command_module._same_lexical_path_component("left", "right") is False
    assert native.calls == [("left", max_units, "right", max_units, True)]


@pytest.mark.parametrize(
    "failure",
    [
        UnicodeEncodeError("utf-16-le", "x", 0, 1, "sensitive encoding detail"),
        OverflowError("sensitive overflow detail"),
        MemoryError("sensitive memory detail"),
    ],
    ids=["unicode-encode", "overflow", "memory"],
)
def test_managed_builder_translates_encoding_length_failures_to_fixed_error(
    monkeypatch: pytest.MonkeyPatch,
    bound_settings: SmartBiSettings,
    failure: Exception,
) -> None:
    real_len = len

    def failing_length(value: object) -> int:
        if isinstance(value, bytes):
            raise failure
        return real_len(cast(Any, value))

    monkeypatch.setattr(command_module, "len", failing_length, raising=False)
    settings = replace(
        bound_settings,
        staging_root=Path(r"D:\CardBI\raw\sensitive-encoding-root"),
    )

    with pytest.raises(ValueError) as error:
        _build(settings)

    assert str(error.value) == "SMARTBI_COMMAND_CONTRACT_INVALID"
    assert "sensitive" not in str(error.value)


@pytest.mark.parametrize(
    ("native_result", "native_failure"),
    [
        (0, None),
        (1, ctypes.ArgumentError("sensitive ctypes detail")),
    ],
    ids=["api-zero", "ctypes-preparation"],
)
def test_managed_builder_translates_native_comparison_failures_to_fixed_error(
    monkeypatch: pytest.MonkeyPatch,
    bound_settings: SmartBiSettings,
    native_result: int,
    native_failure: Exception | None,
) -> None:
    native = _CompareStringOrdinalDouble(native_result, native_failure)
    monkeypatch.setattr(command_module, "ctypes", _CtypesDouble(native))
    settings = replace(
        bound_settings,
        staging_root=Path(r"D:\CardBI\raw\sensitive-native-root"),
    )

    with pytest.raises(ValueError) as error:
        _build(settings)

    assert str(error.value) == "SMARTBI_COMMAND_CONTRACT_INVALID"
    assert "sensitive" not in str(error.value)


@pytest.mark.parametrize(
    "failure",
    [SystemExit("synthetic stop"), KeyboardInterrupt("synthetic interrupt")],
    ids=["system-exit", "keyboard-interrupt"],
)
def test_managed_builder_does_not_translate_process_control_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    bound_settings: SmartBiSettings,
    failure: BaseException,
) -> None:
    real_len = len

    def failing_length(value: object) -> int:
        if isinstance(value, bytes):
            raise failure
        return real_len(cast(Any, value))

    monkeypatch.setattr(command_module, "len", failing_length, raising=False)

    with pytest.raises(type(failure)):
        _build(bound_settings)


@pytest.mark.parametrize(
    ("managed_root", "output_path"),
    [
        (
            Path(r"D:\CardBI\raw\straße"),
            Path(r"D:\CardBI\raw\straße\交易\source.csv"),
        ),
        (
            Path(r"D:\CARDBI\RAW\STAGING"),
            Path("d:/cardbi/raw/staging/attempt/source.csv"),
        ),
    ],
    ids=["unicode-descendant", "ascii-case-and-alternate-separators"],
)
def test_lexical_containment_accepts_ordinal_unicode_and_ascii_case_descendants(
    monkeypatch: pytest.MonkeyPatch,
    managed_root: Path,
    output_path: Path,
) -> None:
    resolved: list[Path] = []

    def record_resolution(path: Path, *, strict: bool = False) -> Path:
        assert strict is False
        resolved.append(path)
        return path

    monkeypatch.setattr(Path, "resolve", record_resolution)

    command_module._require_managed_path("output_path", output_path, managed_root)

    assert resolved == [output_path, managed_root]


def test_plausible_local_descendant_retains_resolution_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_path = Path(r"D:\CardBI\raw\staging\attempt\source.csv")
    managed_root = Path(r"D:\CardBI\raw\staging")
    resolved: list[Path] = []

    def record_resolution(path: Path, *, strict: bool = False) -> Path:
        assert strict is False
        resolved.append(path)
        return path

    monkeypatch.setattr(Path, "resolve", record_resolution)

    command_module._require_managed_path("output_path", output_path, managed_root)

    assert resolved == [output_path, managed_root]
