from dataclasses import FrozenInstanceError, fields, replace
from datetime import datetime, timedelta, timezone, tzinfo
import hashlib
import json
import traceback

import pytest

from cardbi.p0.attestation import (
    ManagedNodeAttestation,
    ManagedNodeAttestationError,
    ManagedNodeAttestationTypeError,
    ManagedNodeAttestationValueError,
)


TEXT_FIELDS = (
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
DIGEST_FIELDS = (
    "cli_artifact_sha256",
    "root_acl_evidence_sha256",
    "time_sync_evidence_sha256",
    "attestation_sha256",
)
TIME_FIELDS = ("cli_expires_at_utc", "observed_at_utc")
EXPECTED_FIELDS = (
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
# Independent wire fixture: never built by a production serialization helper.
EXPECTED_BODY = (
    '{"node_identity":"collector-01","os_identity":"linux",'
    '"service_account":"cardbi-collector","scheduler_identity":"cardbi-p0.timer",'
    '"cli_artifact_sha256":"1111111111111111111111111111111111111111111111111111111111111111",'
    '"cli_version":"1.0.0","cli_expires_at_utc":"2026-11-01T00:00:00Z",'
    '"raw_root":"/srv/cardbi/raw","staging_root":"/srv/cardbi/staging",'
    '"temp_root":"/srv/cardbi/temp",'
    '"root_acl_evidence_sha256":"2222222222222222222222222222222222222222222222222222222222222222",'
    '"database_current_user":"cardbi_collector@collector-01",'
    '"tls_identity":"mysql.cardbi.internal",'
    '"source_account_approval_reference":"approval-source-readonly-01",'
    '"time_sync_evidence_sha256":"3333333333333333333333333333333333333333333333333333333333333333",'
    '"observed_at_utc":"2026-10-09T01:02:03Z"}'
).encode("utf-8")


class StringSubclass(str):
    pass


class DateTimeSubclass(datetime):
    pass


class BytesSubclass(bytes):
    pass


class InvalidTimezone(tzinfo):
    def utcoffset(self, value: datetime | None) -> timedelta | None:
        raise ValueError("DO-NOT-EMIT-TIMEZONE-INPUT")


def _values() -> dict[str, object]:
    return {
        "node_identity": "collector-01",
        "os_identity": "linux",
        "service_account": "cardbi-collector",
        "scheduler_identity": "cardbi-p0.timer",
        "cli_artifact_sha256": "1" * 64,
        "cli_version": "1.0.0",
        "cli_expires_at_utc": datetime(2026, 11, 1, tzinfo=timezone.utc),
        "raw_root": "/srv/cardbi/raw",
        "staging_root": "/srv/cardbi/staging",
        "temp_root": "/srv/cardbi/temp",
        "root_acl_evidence_sha256": "2" * 64,
        "database_current_user": "cardbi_collector@collector-01",
        "tls_identity": "mysql.cardbi.internal",
        "source_account_approval_reference": "approval-source-readonly-01",
        "time_sync_evidence_sha256": "3" * 64,
        "observed_at_utc": datetime(2026, 10, 9, 1, 2, 3, tzinfo=timezone.utc),
    }


def _create(**updates: object) -> ManagedNodeAttestation:
    values = _values()
    values.update(updates)
    return ManagedNodeAttestation.create(**values)  # type: ignore[arg-type]


def _encode(raw: dict[str, object], *, resign: bool = False) -> bytes:
    if resign:
        body = {key: value for key, value in raw.items() if key != "attestation_sha256"}
        raw["attestation_sha256"] = hashlib.sha256(
            json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    return json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def test_create_covers_every_evidence_field_in_canonical_digest() -> None:
    attestation = _create()
    expected_digest = hashlib.sha256(EXPECTED_BODY).hexdigest()
    expected_wire = EXPECTED_BODY[:-1] + f',"attestation_sha256":"{expected_digest}"}}'.encode(
        "utf-8"
    )

    assert tuple(field.name for field in fields(attestation)) == EXPECTED_FIELDS
    assert attestation.canonical_body_bytes() == EXPECTED_BODY
    assert attestation.attestation_sha256 == expected_digest
    assert attestation.to_json_bytes() == expected_wire
    assert ManagedNodeAttestation.from_json_bytes(expected_wire) == attestation
    assert attestation.verify_integrity() is None
    assert attestation.verify_integrity() is None


def test_unicode_is_literal_utf8_and_not_ascii_escaped() -> None:
    attestation = _create(node_identity="受管节点-01")
    encoded = attestation.to_json_bytes()

    assert '"node_identity":"受管节点-01"'.encode("utf-8") in encoded
    assert b"\\u" not in encoded
    assert ManagedNodeAttestation.from_json_bytes(encoded) == attestation
    escaped = json.dumps(json.loads(encoded), separators=(",", ":")).encode("utf-8")
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(escaped)


def test_attestation_is_frozen_and_slotted() -> None:
    attestation = _create()
    with pytest.raises(FrozenInstanceError):
        attestation.node_identity = "changed"  # type: ignore[misc]
    assert not hasattr(attestation, "__dict__")


@pytest.mark.parametrize("field_name", TEXT_FIELDS + DIGEST_FIELDS)
@pytest.mark.parametrize("invalid", [None, True, 1, 1.5, [], {}, StringSubclass("a" * 64)])
def test_constructor_requires_exact_strings(field_name: str, invalid: object) -> None:
    attestation = _create()
    with pytest.raises(ManagedNodeAttestationTypeError) as caught:
        replace(attestation, **{field_name: invalid})
    assert isinstance(caught.value, (ManagedNodeAttestationError, TypeError))


@pytest.mark.parametrize("field_name", TEXT_FIELDS)
@pytest.mark.parametrize("invalid", ["", "   ", "\t", "value\n", "\x00", "value\x7f", "\ud800"])
def test_text_rejects_blank_controls_and_invalid_unicode(field_name: str, invalid: str) -> None:
    with pytest.raises(ManagedNodeAttestationValueError):
        _create(**{field_name: invalid})


@pytest.mark.parametrize("field_name", DIGEST_FIELDS)
@pytest.mark.parametrize("invalid", ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "a" * 63 + "\n"])
def test_digests_require_lowercase_64_hex(field_name: str, invalid: str) -> None:
    with pytest.raises(ManagedNodeAttestationValueError):
        replace(_create(), **{field_name: invalid})


@pytest.mark.parametrize("field_name", TIME_FIELDS)
@pytest.mark.parametrize(
    "invalid",
    [None, True, "2026-10-09T01:02:03Z", DateTimeSubclass(2026, 10, 9, tzinfo=timezone.utc)],
)
def test_times_require_exact_datetimes(field_name: str, invalid: object) -> None:
    with pytest.raises(ManagedNodeAttestationTypeError):
        _create(**{field_name: invalid})


@pytest.mark.parametrize("field_name", TIME_FIELDS)
@pytest.mark.parametrize(
    "invalid",
    [
        datetime(2026, 10, 9),
        datetime(2026, 10, 9, tzinfo=timezone(timedelta(hours=8))),
        datetime(2026, 10, 9, microsecond=1, tzinfo=timezone.utc),
        datetime(2026, 10, 9, tzinfo=timezone.utc, fold=1),
    ],
)
def test_times_reject_naive_non_utc_and_noncanonical_precision(
    field_name: str, invalid: datetime
) -> None:
    with pytest.raises(ManagedNodeAttestationValueError):
        _create(**{field_name: invalid})


def test_contract_preserves_expired_evidence_for_readiness_to_classify() -> None:
    attestation = _create(cli_expires_at_utc=datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert ManagedNodeAttestation.from_json_bytes(attestation.to_json_bytes()) == attestation


@pytest.mark.parametrize("field_name", TIME_FIELDS)
def test_invalid_timezone_errors_are_safe(field_name: str) -> None:
    invalid = datetime(2026, 10, 9, tzinfo=InvalidTimezone())
    with pytest.raises(ManagedNodeAttestationValueError) as caught:
        _create(**{field_name: invalid})
    assert "DO-NOT-EMIT-TIMEZONE-INPUT" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert "DO-NOT-EMIT-TIMEZONE-INPUT" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("field_name", ("raw_root", "staging_root", "temp_root"))
@pytest.mark.parametrize("invalid", ["relative/root", "/", "C:\\", "/srv/../raw", "/srv/./raw"])
def test_roots_require_explicit_absolute_dedicated_locations(field_name: str, invalid: str) -> None:
    with pytest.raises(ManagedNodeAttestationValueError):
        _create(**{field_name: invalid})


@pytest.mark.parametrize(
    "updates",
    [
        {"staging_root": "/srv/cardbi/raw"},
        {"temp_root": "/srv/cardbi/raw/temp"},
        {"raw_root": "/srv/cardbi"},
        {"raw_root": "D:\\CardBI\\raw", "staging_root": "d:\\cardbi\\RAW"},
        {"raw_root": "D:\\CardBI\\raw", "temp_root": "d:/cardbi/raw/temp"},
    ],
)
def test_roots_must_be_distinct_and_nonoverlapping(updates: dict[str, str]) -> None:
    with pytest.raises(ManagedNodeAttestationValueError):
        _create(**updates)


def test_windows_roots_are_preserved_without_filesystem_access() -> None:
    attestation = _create(
        os_identity="windows",
        raw_root="D:\\CardBI\\raw",
        staging_root="D:\\CardBI\\staging",
        temp_root="D:\\CardBI\\temp",
    )
    assert ManagedNodeAttestation.from_json_bytes(attestation.to_json_bytes()) == attestation


@pytest.mark.parametrize("field_name", EXPECTED_FIELDS)
def test_reader_rejects_each_missing_field_even_with_recomputed_digest(field_name: str) -> None:
    raw = json.loads(_create().to_json_bytes())
    del raw[field_name]
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(
            _encode(raw, resign=field_name != "attestation_sha256")
        )


@pytest.mark.parametrize("extra", ["extension", "password", "dsn", "source_data"])
def test_reader_rejects_extra_fields_even_with_recomputed_digest(extra: str) -> None:
    raw = json.loads(_create().to_json_bytes())
    raw[extra] = "forbidden-input-marker"
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(_encode(raw, resign=True))


@pytest.mark.parametrize("field_name", TEXT_FIELDS + DIGEST_FIELDS + TIME_FIELDS)
@pytest.mark.parametrize("invalid", [None, True, 1, [], {}])
def test_reader_does_not_coerce_wrong_runtime_types(field_name: str, invalid: object) -> None:
    raw = json.loads(_create().to_json_bytes())
    raw[field_name] = invalid
    with pytest.raises(ManagedNodeAttestationTypeError):
        ManagedNodeAttestation.from_json_bytes(_encode(raw))


@pytest.mark.parametrize("field_name", TIME_FIELDS)
@pytest.mark.parametrize(
    "invalid",
    [
        "2026-10-09T01:02:03",
        "2026-10-09T01:02:03+00:00",
        "2026-10-09T09:02:03+08:00",
        "2026-10-09T01:02:03.000000Z",
        "2026-10-9T01:02:03Z",
        "not-a-time",
    ],
)
def test_reader_rejects_noncanonical_time_even_if_resigned(field_name: str, invalid: str) -> None:
    raw = json.loads(_create().to_json_bytes())
    raw[field_name] = invalid
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(_encode(raw, resign=True))


@pytest.mark.parametrize("field_name", EXPECTED_FIELDS)
def test_reader_rejects_duplicate_fields(field_name: str) -> None:
    canonical = _create().to_json_bytes()
    raw = json.loads(canonical)
    duplicate = (
        canonical[:-1] + f',"{field_name}":'.encode() + json.dumps(raw[field_name]).encode() + b"}"
    )
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(duplicate)


def test_reader_rejects_reordered_fields_even_if_resigned() -> None:
    raw = json.loads(_create().to_json_bytes())
    reordered = {key: raw[key] for key in reversed(EXPECTED_FIELDS)}
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(_encode(reordered, resign=True))


@pytest.mark.parametrize(
    "invalid",
    ["{}", bytearray(b"{}"), memoryview(b"{}"), BytesSubclass(b"{}"), None],
)
def test_reader_requires_exact_bytes(invalid: object) -> None:
    with pytest.raises(ManagedNodeAttestationTypeError):
        ManagedNodeAttestation.from_json_bytes(invalid)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "invalid",
    [b"", b"\xff", b"\xef\xbb\xbf{}", b"{", b"[]", b"null", b"true", b"NaN", b"Infinity"],
)
def test_reader_rejects_invalid_utf8_json_and_nonobjects(invalid: bytes) -> None:
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(invalid)


@pytest.mark.parametrize("encoding", ["indent", "newline", "spaces", "escaped-slash"])
def test_reader_accepts_only_its_own_canonical_encoding(encoding: str) -> None:
    canonical = _create().to_json_bytes()
    if encoding == "indent":
        invalid = json.dumps(json.loads(canonical), indent=2).encode("utf-8")
    elif encoding == "newline":
        invalid = canonical + b"\n"
    elif encoding == "spaces":
        invalid = canonical.replace(b":", b": ")
    else:
        invalid = canonical.replace(b"/", b"\\/")
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(invalid)


@pytest.mark.parametrize("field_name", TEXT_FIELDS + DIGEST_FIELDS[:-1] + TIME_FIELDS)
def test_every_evidence_value_is_covered_by_digest(field_name: str) -> None:
    attestation = _create()
    value = getattr(attestation, field_name)
    if field_name in TIME_FIELDS:
        changed = value + timedelta(seconds=1)
    elif field_name in DIGEST_FIELDS:
        changed = "f" * 64
    else:
        changed = value + "-changed"
    with pytest.raises(ManagedNodeAttestationValueError):
        replace(attestation, **{field_name: changed})


@pytest.mark.parametrize("field_name", EXPECTED_FIELDS)
def test_in_memory_tampering_fails_repeatable_integrity_and_serialization(field_name: str) -> None:
    attestation = _create()
    value = getattr(attestation, field_name)
    if field_name in TIME_FIELDS:
        changed = value + timedelta(seconds=1)
    elif field_name in DIGEST_FIELDS:
        changed = "f" * 64
    else:
        changed = value + "-changed"
    object.__setattr__(attestation, field_name, changed)

    for operation in (attestation.verify_integrity, attestation.to_json_bytes):
        with pytest.raises(ManagedNodeAttestationValueError):
            operation()
    with pytest.raises(ManagedNodeAttestationValueError):
        attestation.verify_integrity()


def test_reader_rejects_wrong_digest_and_payload_tampering() -> None:
    canonical = _create().to_json_bytes()
    tampered = canonical.replace(b"collector-01", b"collector-02", 1)
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(tampered)
    raw = json.loads(canonical)
    raw["attestation_sha256"] = "0" * 64
    with pytest.raises(ManagedNodeAttestationValueError):
        ManagedNodeAttestation.from_json_bytes(_encode(raw))


@pytest.mark.parametrize("failure", ["unicode", "json", "time", "field", "type", "digest"])
def test_errors_do_not_echo_invalid_payload_or_chained_parser_details(failure: str) -> None:
    marker = "DO-NOT-EMIT-INVALID-INPUT"
    raw = json.loads(_create().to_json_bytes())
    if failure == "unicode":
        data = marker.encode() + b"\xff"
    elif failure == "json":
        data = ('{"' + marker).encode()
    elif failure == "time":
        raw["observed_at_utc"] = marker
        data = _encode(raw)
    elif failure == "field":
        raw[marker] = marker
        data = _encode(raw)
    elif failure == "type":
        raw["node_identity"] = {marker: marker}
        data = _encode(raw)
    else:
        raw["attestation_sha256"] = marker
        data = _encode(raw)

    with pytest.raises(ManagedNodeAttestationError) as caught:
        ManagedNodeAttestation.from_json_bytes(data)
    assert marker not in str(caught.value)
    assert marker not in repr(caught.value.args)
    assert caught.value.__cause__ is None
    assert "json.decoder.JSONDecodeError" not in "".join(traceback.format_exception(caught.value))
