"""Strict local wire tests with synthetic envelopes, never source/publication proof."""

from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import importlib
import json

import pytest

from cardbi.contracts.report_input import SafeCode, SnapshotContractError, _canonical, _wire
from cardbi.local_validation.contracts import LocalMerchantKey, LocalPolicy
from tests.helpers.local_validation import AUB
from tests.unit.local_validation.test_report_builder import GENERATED, builder, fixture, spec


SYNTHETIC_CREDENTIAL = "sentinel-not-an-error-detail"


def codec():
    return importlib.import_module("cardbi.local_validation.serialization")


@pytest.fixture
def envelope():
    bundle, receipts = fixture()
    return builder(bundle).build(
        receipts, spec(merchant_keys=(LocalMerchantKey(AUB, "0003/branch"),))
    )


def wire(envelope):
    return json.loads(_canonical(_wire(envelope)))


def at(value, path):
    for key in path:
        value = value[key]
    return value


def test_exact_canonical_roundtrip_bytes_text_and_driver_dict(envelope):
    api = codec()
    expected = _canonical(_wire(envelope))
    encoded = api.local_report_envelope_to_json(envelope)
    assert type(encoded) is bytes and encoded == expected
    assert b'"generated_at_utc":"2026-10-19T01:00:00.000000Z"' in encoded
    assert b'"currency":"USD"' in encoded and b'"value":"13.00"' in encoded
    assert b'"qualification_proven":false' in encoded
    for payload in (
        encoded,
        encoded.decode(),
        wire(envelope),
        json.dumps(wire(envelope), indent=2),
    ):
        restored = api.local_report_envelope_from_json(payload)
        assert restored == envelope
        assert _wire(restored) == _wire(envelope)
        assert api.local_report_envelope_to_json(restored) == expected
        assert type(restored.request.merchant_keys) is tuple
        assert type(restored.provenance.receipts) is tuple
        assert restored.provenance.generated_at_utc == GENERATED
        assert isinstance(restored.provenance.generated_at_utc, datetime)
        metric = next(
            m
            for r in restored.model.chapters[0].modules[0].rows
            for m in r.metrics
            if m.metric_id == "consumption.attempt_amount" and m.currency == "USD"
        )
        assert type(metric.value) is Decimal and metric.value == Decimal("13.00")


@pytest.mark.parametrize(
    "path",
    (
        (),
        ("request",),
        ("request", "window"),
        ("request", "filters"),
        ("request", "merchant_keys", 0),
        ("provenance",),
        ("provenance", "receipts", 0),
        ("provenance", "receipts", 0, "reuse_key"),
        ("provenance", "receipts", 0, "reuse_key", "launch_key"),
        ("provenance", "dependencies", 0),
        ("model",),
        ("model", "request"),
        ("model", "request", "filters"),
        ("model", "coverage"),
        ("model", "coverage", "cells", 0),
        ("model", "coverage", "cells", 0, "batch_identity"),
        ("model", "chapters", 0),
        ("model", "chapters", 0, "modules", 0),
        ("model", "chapters", 0, "modules", 0, "capability"),
        ("model", "chapters", 0, "modules", 0, "rows", 0),
        ("model", "chapters", 0, "modules", 0, "rows", 0, "metrics", 0),
    ),
)
def test_unknown_nested_keys_are_not_silently_ignored(envelope, path):
    payload = wire(envelope)
    at(payload, path)["sensitive_unrecognized_key"] = {"nested": "must reject"}
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_from_json(payload)


@pytest.mark.parametrize(
    "path",
    (
        ("contract_version",),
        ("request", "filters"),
        ("provenance", "qualification_proven"),
        ("provenance", "receipts", 0, "duplicate_count"),
        ("model", "chapters", 0, "modules", 0, "rows", 0, "metrics", 0, "reason_codes"),
    ),
)
def test_missing_nested_fields_are_rejected(envelope, path):
    payload = wire(envelope)
    del at(payload, path[:-1])[path[-1]]
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_from_json(payload)


@pytest.mark.parametrize(
    "path,replacement",
    (
        (("mode",), "synthetic"),
        (("mode",), "qualified"),
        (("contract_version",), "cardbi.report-input.v1"),
        (("provenance", "qualification_proven"), True),
        (("provenance", "qualification_proven"), 0),
        (("provenance", "source_time_interpretation"), "UTC"),
        (("provenance", "receipts", 0, "raw_count"), True),
        (("provenance", "receipts", 0, "raw_count"), None),
        (("provenance", "receipts", 0, "raw_count"), "6"),
        (("provenance", "receipts", 0, "reuse_key", "launch_key", "mode"), "synthetic"),
        (("provenance", "generated_at_utc"), "2026-10-19T01:00:00"),
        (("provenance", "generated_at_utc"), "2026-10-19T09:00:00+08:00"),
        (("provenance", "generated_at_utc"), "2026-10-19T01:00:00+00:00"),
        (("request", "filters", "currencies"), "USD"),
    ),
)
def test_exact_version_mode_types_and_canonical_utc_are_required(envelope, path, replacement):
    payload = wire(envelope)
    at(payload, path[:-1])[path[-1]] = replacement
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_from_json(payload)


@pytest.mark.parametrize(
    "path,replacement",
    (
        (("snapshot_id",), "f" * 64),
        (("model", "snapshot_id"), "f" * 64),
        (("model", "manifest_sha256"), "f" * 64),
        (("request", "merchant_keys", 0, "merchant_id"), "other"),
        (("request", "merchant_keys", 0, "institution_id"), "101590000109"),
        (("model", "request", "report_id"), "f" * 64),
        (("provenance", "receipts", 0, "duplicate_count"), 999),
        (("provenance", "receipts", 0, "member_sha256"), "f" * 64),
        (("provenance", "generated_at_utc"), "2026-10-19T02:00:00.000000Z"),
        (("model", "coverage", "cells", 0, "input_version_id"), "f" * 64),
    ),
)
def test_local_snapshot_request_receipt_generation_and_model_bindings_reject_tampering(
    envelope, path, replacement
):
    payload = wire(envelope)
    at(payload, path[:-1])[path[-1]] = replacement
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_from_json(payload)


def test_rehashed_receipt_dependency_cannot_disagree_with_manifest(envelope):
    from dataclasses import replace
    from cardbi.local_validation.report_builder import local_report_receipts_sha256

    changed = replace(envelope.provenance.receipts[0], raw_sha256="f" * 64)
    receipts = (changed, *envelope.provenance.receipts[1:])
    dependencies = tuple(
        replace(d, sha256=local_report_receipts_sha256(receipts))
        if d.kind == "local:report-receipts"
        else d
        for d in envelope.provenance.dependencies
    )
    forged = replace(
        envelope,
        provenance=replace(envelope.provenance, receipts=receipts, dependencies=dependencies),
        model=replace(envelope.model, dependency_versions=dependencies),
    )
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_to_json(forged)
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_from_json(wire(forged))


@pytest.mark.parametrize("token", ("NaN", "Infinity", "-Infinity", "1e309", "1.25"))
def test_json_nonfinite_or_float_numbers_are_rejected(envelope, token):
    payload = (
        _canonical(_wire(envelope)).decode().replace('"raw_count":6', '"raw_count":' + token, 1)
    )
    assert token in payload
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_from_json(payload)


@pytest.mark.parametrize("key", ("mode", "receipt_id", "raw_count"))
def test_duplicate_json_keys_are_rejected_at_every_level(envelope, key):
    payload = _canonical(_wire(envelope)).decode()
    payload = payload.replace(f'"{key}":', f'"{key}":"sensitive duplicate","{key}":', 1)
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_from_json(payload)


def test_nested_json_strings_noncanonical_money_and_collection_types_reject(envelope):
    base = wire(envelope)
    variants = []
    for key in ("model", "request", "provenance"):
        payload = deepcopy(base)
        payload[key] = json.dumps(payload[key])
        variants.append(payload)
    payload = deepcopy(base)
    payload["request"]["merchant_keys"] = tuple(payload["request"]["merchant_keys"])
    variants.append(payload)
    for value in ("1.300E1", "13.000", 13.0):
        payload = deepcopy(base)
        metric = next(
            m
            for m in payload["model"]["chapters"][0]["modules"][0]["rows"][0]["metrics"]
            if m["metric_id"] == "consumption.attempt_amount" and m["currency"] == "USD"
        )
        metric["value"] = value
        variants.append(payload)
    for payload in variants:
        with pytest.raises(SnapshotContractError):
            codec().local_report_envelope_from_json(payload)


def test_payload_limits_utf8_and_no_bare_model_or_authority_conversion(envelope, monkeypatch):
    api = codec()
    encoded = api.local_report_envelope_to_json(envelope)
    for payload in (envelope.model, wire(envelope.model), b"\xff", [], None, 1):
        with pytest.raises(SnapshotContractError):
            api.local_report_envelope_from_json(payload)
    with pytest.raises(SnapshotContractError):
        api.local_report_envelope_to_json(envelope.model)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        api.local_report_envelope_from_json(b" " * (LocalPolicy().max_html_bytes + 1))
    monkeypatch.setattr(api, "MAX_PAYLOAD_BYTES", len(encoded) - 1)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        api.local_report_envelope_to_json(envelope)
    for payload in (encoded, encoded.decode(), wire(envelope)):
        with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
            api.local_report_envelope_from_json(payload)


def test_codec_errors_do_not_retain_sensitive_payload_or_exception_context(envelope):
    for payload in (
        json.dumps({"sensitive_password": SYNTHETIC_CREDENTIAL}, separators=(",", ":"))[:-1],
        b"\xff",
        {"model": "sentinel-not-an-error-detail"},
        {"mode": float("nan")},
    ):
        with pytest.raises(SnapshotContractError) as caught:
            codec().local_report_envelope_from_json(payload)
        assert caught.value.code in SafeCode._value2member_map_
        assert "sentinel" not in str(caught.value) and "password" not in repr(caught.value)
        assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_extracted_binding_check_is_shared_with_html_renderer(envelope):
    from dataclasses import replace
    from cardbi.local_validation.rendering import render_local_html

    forged = replace(
        envelope,
        model=replace(
            envelope.model,
            coverage=replace(
                envelope.model.coverage,
                cells=(
                    replace(envelope.model.coverage.cells[0], input_version_id="f" * 64),
                    *envelope.model.coverage.cells[1:],
                ),
            ),
        ),
    )
    with pytest.raises(SnapshotContractError):
        render_local_html(forged)


@pytest.mark.parametrize("collection", ("receipts", "dependencies"))
def test_identity_bound_arrays_require_the_builders_canonical_order(envelope, collection):
    payload = wire(envelope)
    payload["provenance"][collection].reverse()
    if collection == "dependencies":
        payload["model"]["dependency_versions"].reverse()
        payload["model"]["metric_versions"].reverse()
    with pytest.raises(SnapshotContractError):
        codec().local_report_envelope_from_json(payload)


def test_malicious_nesting_cycles_and_non_json_driver_types_are_safe(envelope):
    circular = {}
    circular["cycle"] = circular
    payloads = [
        circular,
        "[" * 2000 + "]" * 2000,
        {1: "invalid key"},
        {"nested": Decimal("1.0")},
        {"nested": float("nan")},
    ]
    for payload in payloads:
        with pytest.raises(SnapshotContractError) as caught:
            codec().local_report_envelope_from_json(payload)
        assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_fresh_codec_import_does_not_load_source_db_or_html_dependencies():
    import subprocess
    import sys

    script = """
import importlib.abc, sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if (fullname.startswith(('sqlalchemy', 'jinja2', 'reportlab', 'cardbi.connector'))
                or fullname in ('cardbi.local_validation.source',
                    'cardbi.local_validation.repository', 'cardbi.local_validation.storage',
                    'cardbi.local_validation.settings', 'cardbi.local_validation.security')):
            raise AssertionError('codec imported a forbidden execution dependency')
sys.meta_path.insert(0, Guard())
import cardbi.local_validation.serialization
"""
    outcome = subprocess.run([sys.executable, "-c", script], capture_output=True, check=False)
    assert outcome.returncode == 0, "local codec violated pure dependency boundary"


def test_incomplete_bypassed_dto_cannot_escape_encoder_as_a_raw_exception():
    from cardbi.local_validation.contracts import LocalReportEnvelope

    incomplete = object.__new__(LocalReportEnvelope)
    with pytest.raises(SnapshotContractError) as caught:
        codec().local_report_envelope_to_json(incomplete)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
