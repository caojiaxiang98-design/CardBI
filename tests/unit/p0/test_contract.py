from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json

import pytest

from cardbi.contracts import BatchIdentity
from cardbi.p0.contract import (
    P0_MANIFEST_V1,
    P0CampaignManifest,
    P0Institution,
    P0Unit,
    build_round3_manifest,
)


RESOURCE_ID = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"
EXPECTED_SHA256 = "9b65957f51099ade5eb755a9712622598ffb5156affcf63f368183f1efe10e3d"
EXPECTED_INSTITUTIONS = (
    ("100570000001", "AUB"),
    ("101590000109", "SwiftPass(HongKong)"),
)
EXPECTED_UNITS = (
    (1, "2026-08-01", "100570000001"),
    (2, "2026-08-01", "101590000109"),
    (3, "2026-08-02", "100570000001"),
    (4, "2026-08-02", "101590000109"),
    (5, "2026-08-03", "100570000001"),
    (6, "2026-08-03", "101590000109"),
    (7, "2026-08-04", "100570000001"),
    (8, "2026-08-04", "101590000109"),
    (9, "2026-08-05", "100570000001"),
    (10, "2026-08-05", "101590000109"),
    (11, "2026-08-06", "100570000001"),
    (12, "2026-08-06", "101590000109"),
    (13, "2026-08-07", "100570000001"),
    (14, "2026-08-07", "101590000109"),
)


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


class DateSubclass(date):
    pass


class DateTimeSubclass(datetime):
    pass


class BatchIdentitySubclass(BatchIdentity):
    pass


class InstitutionSubclass(P0Institution):
    pass


class UnitSubclass(P0Unit):
    pass


def _manifest_values(manifest: P0CampaignManifest) -> dict[str, object]:
    return {
        "contract_version": manifest.contract_version,
        "campaign_id": manifest.campaign_id,
        "timezone": manifest.timezone,
        "source_timestamp_semantics": manifest.source_timestamp_semantics,
        "institutions": manifest.institutions,
        "units": manifest.units,
        "created_at_utc": manifest.created_at_utc,
        "created_by": manifest.created_by,
        "manifest_sha256": manifest.manifest_sha256,
    }


def _create_manifest(manifest: P0CampaignManifest, **updates: object) -> P0CampaignManifest:
    values = _manifest_values(manifest)
    values.pop("manifest_sha256")
    values.update(updates)
    return P0CampaignManifest.create(**values)  # type: ignore[arg-type]


def _manifest_unit_values(unit: P0Unit) -> dict[str, object]:
    return {
        "ordinal": unit.ordinal,
        "batch_identity": unit.batch_identity,
        "source_alias": unit.source_alias,
        "start_date": unit.start_date,
        "end_date": unit.end_date,
        "limit": unit.limit,
    }


def _resign_after_object_bypass(manifest: P0CampaignManifest) -> None:
    digest = hashlib.sha256(manifest._canonical_body_bytes_unchecked()).hexdigest()
    object.__setattr__(manifest, "manifest_sha256", digest)


def _replacement_unit(
    unit: P0Unit,
    *,
    institution_id: str | None = None,
    business_date: date | None = None,
    ordinal: int | None = None,
) -> P0Unit:
    replacement_date = business_date or unit.batch_identity.business_date
    return P0Unit(
        ordinal=ordinal or unit.ordinal,
        batch_identity=BatchIdentity(
            source_resource_id=unit.batch_identity.source_resource_id,
            institution_id=institution_id or unit.batch_identity.institution_id,
            business_date=replacement_date,
        ),
        source_alias=unit.source_alias,
        start_date=replacement_date,
        end_date=replacement_date,
        limit=None,
    )


def test_builds_exact_fourteen_unit_campaign_in_canonical_order() -> None:
    manifest = build_round3_manifest()

    assert manifest == P0_MANIFEST_V1
    assert manifest is not P0_MANIFEST_V1
    assert manifest.contract_version == 1
    assert manifest.campaign_id == "round3-p0-capability-validation-v1"
    assert manifest.timezone == "Asia/Shanghai"
    assert manifest.source_timestamp_semantics == "timezone_unconfirmed"
    assert (
        tuple(
            (institution.institution_id, institution.name) for institution in manifest.institutions
        )
        == EXPECTED_INSTITUTIONS
    )
    assert (
        tuple(
            (
                unit.ordinal,
                unit.batch_identity.business_date.isoformat(),
                unit.batch_identity.institution_id,
            )
            for unit in manifest.units
        )
        == EXPECTED_UNITS
    )
    assert len({unit.batch_identity for unit in manifest.units}) == 14

    for unit in manifest.units:
        business_date = unit.batch_identity.business_date.isoformat()
        assert type(unit.batch_identity) is BatchIdentity
        assert unit.batch_identity.source_resource_id == RESOURCE_ID
        assert dict(unit.source_parameters) == {
            "source_alias": "card_order2.v1",
            "institution_id": unit.batch_identity.institution_id,
            "start_date": business_date,
            "end_date": business_date,
        }
        assert unit.start_date == unit.end_date == unit.batch_identity.business_date
        assert unit.limit is None


def test_manifest_uses_stable_canonical_utf8_json_and_sha256() -> None:
    manifest = build_round3_manifest()
    encoded = manifest.to_json_bytes()

    assert manifest.created_at_utc == datetime(2026, 10, 8, tzinfo=timezone.utc)
    assert manifest.created_by == "cardbi.round3.p0.contract"
    assert manifest.manifest_sha256 == EXPECTED_SHA256
    assert hashlib.sha256(manifest.canonical_body_bytes()).hexdigest() == EXPECTED_SHA256
    assert not encoded.endswith(b"\n")
    assert encoded.decode("utf-8").startswith(
        '{"contract_version":1,"campaign_id":"round3-p0-capability-validation-v1",'
        '"timezone":"Asia/Shanghai","source_timestamp_semantics":"timezone_unconfirmed"'
    )
    assert encoded.decode("utf-8").endswith(f'"manifest_sha256":"{EXPECTED_SHA256}"}}')
    assert P0CampaignManifest.from_json_bytes(encoded) == manifest


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("contract_version", True),
        ("contract_version", IntegerSubclass(1)),
        ("campaign_id", StringSubclass("round3-p0-capability-validation-v1")),
        ("timezone", StringSubclass("Asia/Shanghai")),
        ("source_timestamp_semantics", StringSubclass("timezone_unconfirmed")),
        ("institutions", list(build_round3_manifest().institutions)),
        ("institutions", (InstitutionSubclass("100570000001", "AUB"),)),
        ("units", list(build_round3_manifest().units)),
        ("units", (UnitSubclass(**_manifest_unit_values(build_round3_manifest().units[0])),)),
        (
            "created_at_utc",
            DateTimeSubclass(2026, 10, 8, tzinfo=timezone.utc),
        ),
        ("created_by", StringSubclass("cardbi.round3.p0.contract")),
        ("manifest_sha256", StringSubclass(EXPECTED_SHA256)),
    ],
)
def test_manifest_rejects_non_exact_runtime_types(field_name: str, invalid_value: object) -> None:
    values = _manifest_values(build_round3_manifest())
    values[field_name] = invalid_value

    with pytest.raises(TypeError, match=field_name):
        P0CampaignManifest(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("ordinal", True),
        ("ordinal", IntegerSubclass(1)),
        (
            "batch_identity",
            BatchIdentitySubclass(RESOURCE_ID, "100570000001", date(2026, 8, 1)),
        ),
        ("source_alias", StringSubclass("card_order2.v1")),
        ("start_date", DateSubclass(2026, 8, 1)),
        ("end_date", datetime(2026, 8, 1)),
        ("limit", 0),
    ],
)
def test_unit_rejects_non_exact_runtime_types(field_name: str, invalid_value: object) -> None:
    values = _manifest_unit_values(build_round3_manifest().units[0])
    values[field_name] = invalid_value

    with pytest.raises(TypeError, match=field_name):
        P0Unit(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("case", "error_type", "error_match"),
    [
        ("source_resource_id_subclass", TypeError, "source_resource_id"),
        ("institution_id_subclass", TypeError, "institution_id"),
        ("alternate_source_alias", ValueError, "source alias"),
        ("alternate_resource_id", ValueError, "approved registry"),
    ],
)
def test_unit_constructor_rejects_nested_identity_and_source_boundary_changes(
    case: str, error_type: type[Exception], error_match: str
) -> None:
    unit = build_round3_manifest().units[0]
    values = _manifest_unit_values(unit)
    identity = unit.batch_identity

    if case == "source_resource_id_subclass":
        values["batch_identity"] = BatchIdentity(
            StringSubclass(identity.source_resource_id),
            identity.institution_id,
            identity.business_date,
        )
    elif case == "institution_id_subclass":
        values["batch_identity"] = BatchIdentity(
            identity.source_resource_id,
            StringSubclass(identity.institution_id),
            identity.business_date,
        )
    elif case == "alternate_source_alias":
        values["source_alias"] = "card_order2.alternate"
    else:
        values["batch_identity"] = BatchIdentity(
            "Ialternate-resource",
            identity.institution_id,
            identity.business_date,
        )

    with pytest.raises(error_type, match=error_match):
        P0Unit(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("institution_id", StringSubclass("100570000001")),
        ("name", StringSubclass("AUB")),
    ],
)
def test_institution_rejects_non_exact_runtime_types(
    field_name: str, invalid_value: object
) -> None:
    values: dict[str, object] = {"institution_id": "100570000001", "name": "AUB"}
    values[field_name] = invalid_value

    with pytest.raises(TypeError, match=field_name):
        P0Institution(**values)  # type: ignore[arg-type]


def test_manifest_rejects_duplicate_missing_multiday_and_reordered_units() -> None:
    manifest = build_round3_manifest()
    first = manifest.units[0]

    duplicate_last = replace(
        first,
        ordinal=14,
    )
    with pytest.raises(ValueError, match="duplicate"):
        _create_manifest(manifest, units=manifest.units[:-1] + (duplicate_last,))

    with pytest.raises(ValueError, match="exactly 14"):
        _create_manifest(manifest, units=manifest.units[:-1])

    with pytest.raises(ValueError, match="one business date"):
        multi_day = replace(first, end_date=first.end_date + timedelta(days=1))
        _create_manifest(manifest, units=(multi_day,) + manifest.units[1:])

    reordered = (manifest.units[1], manifest.units[0], *manifest.units[2:])
    with pytest.raises(ValueError, match="canonical order"):
        _create_manifest(manifest, units=reordered)


@pytest.mark.parametrize(
    ("case", "error_match"),
    [
        ("altered_institution_id_mapping", "closed canonical registry"),
        ("altered_institution_name_mapping", "closed canonical registry"),
        ("out_of_window_identity", "exact seven-day two-institution scope"),
        ("additional_identity", "exactly 14"),
        ("replacement_identity", "exact seven-day two-institution scope"),
    ],
)
def test_manifest_create_rejects_frozen_scope_variants(case: str, error_match: str) -> None:
    manifest = build_round3_manifest()
    first = manifest.units[0]
    updates: dict[str, object]

    if case == "altered_institution_id_mapping":
        updates = {
            "institutions": (
                P0Institution("100570" + "000099", "AUB"),
                manifest.institutions[1],
            )
        }
    elif case == "altered_institution_name_mapping":
        updates = {
            "institutions": (
                P0Institution("100570000001", "Altered AUB"),
                manifest.institutions[1],
            )
        }
    elif case == "out_of_window_identity":
        replacement = _replacement_unit(first, business_date=date(2026, 7, 31))
        updates = {"units": (replacement, *manifest.units[1:])}
    elif case == "additional_identity":
        additional = _replacement_unit(
            first,
            business_date=date(2026, 8, 8),
            ordinal=15,
        )
        updates = {"units": (*manifest.units, additional)}
    else:
        replacement = _replacement_unit(first, institution_id="100570" + "000099")
        updates = {"units": (replacement, *manifest.units[1:])}

    with pytest.raises(ValueError, match=error_match):
        _create_manifest(manifest, **updates)


@pytest.mark.parametrize(
    ("case", "error_type", "error_match"),
    [
        ("source_resource_id_subclass", TypeError, "source_resource_id"),
        ("institution_id_subclass", TypeError, "institution_id"),
        ("alternate_source_alias", ValueError, "source alias"),
        ("alternate_resource_id", ValueError, "approved registry"),
        ("altered_institution_id_mapping", ValueError, "closed canonical registry"),
        ("altered_institution_name_mapping", ValueError, "closed canonical registry"),
        ("out_of_window_identity", ValueError, "exact seven-day two-institution scope"),
        ("additional_identity", ValueError, "exactly 14"),
        ("replacement_identity", ValueError, "exact seven-day two-institution scope"),
    ],
)
def test_verify_integrity_rejects_resigned_nested_boundary_tampering(
    case: str, error_type: type[Exception], error_match: str
) -> None:
    manifest = P0CampaignManifest.from_json_bytes(build_round3_manifest().to_json_bytes())
    first = manifest.units[0]
    identity = first.batch_identity

    if case == "source_resource_id_subclass":
        object.__setattr__(
            identity,
            "source_resource_id",
            StringSubclass(identity.source_resource_id),
        )
    elif case == "institution_id_subclass":
        object.__setattr__(
            identity,
            "institution_id",
            StringSubclass(identity.institution_id),
        )
    elif case == "alternate_source_alias":
        object.__setattr__(first, "source_alias", "card_order2.alternate")
    elif case == "alternate_resource_id":
        object.__setattr__(identity, "source_resource_id", "Ialternate-resource")
    elif case == "altered_institution_id_mapping":
        object.__setattr__(manifest.institutions[0], "institution_id", "100570" + "000099")
    elif case == "altered_institution_name_mapping":
        object.__setattr__(manifest.institutions[0], "name", "Altered AUB")
    elif case == "out_of_window_identity":
        replacement_date = date(2026, 7, 31)
        object.__setattr__(identity, "business_date", replacement_date)
        object.__setattr__(first, "start_date", replacement_date)
        object.__setattr__(first, "end_date", replacement_date)
    elif case == "additional_identity":
        additional = _replacement_unit(
            first,
            business_date=date(2026, 8, 8),
            ordinal=15,
        )
        object.__setattr__(manifest, "units", (*manifest.units, additional))
    else:
        object.__setattr__(identity, "institution_id", "100570" + "000099")

    _resign_after_object_bypass(manifest)
    with pytest.raises(error_type, match=error_match):
        manifest.verify_integrity()


def test_creation_metadata_changes_digest_but_not_unit_identity() -> None:
    manifest = build_round3_manifest()
    changed = _create_manifest(
        manifest,
        created_at_utc=manifest.created_at_utc + timedelta(seconds=1),
        created_by="cardbi.round3.p0.acceptance",
    )

    assert tuple(unit.batch_identity for unit in changed.units) == tuple(
        unit.batch_identity for unit in manifest.units
    )
    assert changed.manifest_sha256 != manifest.manifest_sha256


def test_manifest_is_deeply_immutable_and_detects_post_read_tampering() -> None:
    manifest = P0CampaignManifest.from_json_bytes(build_round3_manifest().to_json_bytes())

    with pytest.raises(FrozenInstanceError):
        manifest.campaign_id = "changed"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        manifest.units[0].ordinal = 99  # type: ignore[misc]
    with pytest.raises(TypeError):
        manifest.units[0].source_parameters["source_alias"] = "changed"  # type: ignore[index]

    object.__setattr__(manifest.institutions[0], "name", "changed")
    with pytest.raises(ValueError, match="manifest_sha256"):
        manifest.verify_integrity()


def test_reader_rejects_tampering_extensions_duplicates_and_reordered_fields() -> None:
    canonical = build_round3_manifest().to_json_bytes()
    tampered = canonical.replace(b'"name":"AUB"', b'"name":"AUX"', 1)
    with pytest.raises(ValueError, match="manifest_sha256"):
        P0CampaignManifest.from_json_bytes(tampered)

    parsed = json.loads(canonical)
    extended = dict(parsed)
    extended["extension"] = "forbidden"
    extended_bytes = json.dumps(extended, ensure_ascii=False, separators=(",", ":")).encode()
    with pytest.raises(ValueError, match="fields"):
        P0CampaignManifest.from_json_bytes(extended_bytes)

    duplicate = canonical.replace(
        b'{"contract_version":1,',
        b'{"contract_version":1,"contract_version":1,',
        1,
    )
    with pytest.raises(ValueError, match="duplicate"):
        P0CampaignManifest.from_json_bytes(duplicate)

    reordered = {
        "campaign_id": parsed["campaign_id"],
        "contract_version": parsed["contract_version"],
        **{
            key: value
            for key, value in parsed.items()
            if key not in {"campaign_id", "contract_version"}
        },
    }
    reordered_bytes = json.dumps(reordered, ensure_ascii=False, separators=(",", ":")).encode()
    with pytest.raises(ValueError, match="canonical field order"):
        P0CampaignManifest.from_json_bytes(reordered_bytes)


@pytest.mark.parametrize("invalid", ["not-bytes", bytearray(b"{}"), memoryview(b"{}")])
def test_reader_requires_exact_bytes(invalid: object) -> None:
    with pytest.raises(TypeError, match="data"):
        P0CampaignManifest.from_json_bytes(invalid)  # type: ignore[arg-type]
