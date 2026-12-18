"""Offline contracts for bounded added-field parsing (synthetic inputs only)."""
import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def helper():
    path = Path(__file__).resolve().parents[2] / 'ops/local-validation/verified_source_fields.py'
    assert path.exists(), 'bounded source-field helper is not implemented'
    spec = importlib.util.spec_from_file_location('verified_source_fields', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('raw,status', [(None, 'blank'), ('', 'blank'), ('  ', 'blank'),
    ('null', 'null'), ('{}', 'missing_key'), ('{"issuerCardInfo":null}', 'null')])
def test_empty_states(helper, raw, status):
    fields, quality = helper.parse_issuer_fields(raw)
    assert fields == dict.fromkeys(('issuer_name', 'issuer_country_code'))
    assert quality == dict.fromkeys(fields, status)


def test_exact_paths_and_raw_values(helper):
    raw = json.dumps({'issuer': 'ignored', 'secret': 'DO_NOT_LEAK', 'issuerCardInfo': {
        'issuer': ' Bank ', 'issuerCountryCode': 'unverified', 'pan': 'DO_NOT_LEAK'}})
    assert helper.parse_issuer_fields(raw) == (
        {'issuer_name': ' Bank ', 'issuer_country_code': 'unverified'},
        {'issuer_name': 'value', 'issuer_country_code': 'value'})


def test_independent_quality(helper):
    assert helper.parse_issuer_fields('{"issuerCardInfo":{"issuer":"  "}}') == (
        {'issuer_name': None, 'issuer_country_code': None},
        {'issuer_name': 'blank', 'issuer_country_code': 'missing_key'})
    assert helper.parse_issuer_fields('{"issuerCardInfo":{"issuer":null}}')[1]['issuer_name'] == 'null'


@pytest.mark.parametrize('raw', ['{DO_NOT_LEAK', '[]', '42', '"DO_NOT_LEAK"',
    '{"x":1,"x":2}', '{"issuerCardInfo":{"issuer":"a","issuer":"b"}}',
    '{"issuerCardInfo":[]}', '{"issuerCardInfo":{"issuer":42}}',
    '{"issuerCardInfo":{"issuerCountryCode":false}}',
    '{"issuerCardInfo":{"issuer":{}}}', '{"x":NaN}',
    json.dumps({'issuerCardInfo': {'issuer': 'a' * 257}}),
    json.dumps({'issuerCardInfo': {'issuerCountryCode': 'a' * 17}}),
    json.dumps({'issuerCardInfo': {'issuer': '4111 1111 1111 1111'}}),
    json.dumps({'issuerCardInfo': {'issuerCountryCode': '4111111111111111'}}),
    ' ' * (1024 * 1024 + 1), '界' * (1024 * 1024 // 3 + 1), 3], ids=lambda value: str(type(value).__name__) + '-' + str(len(str(value))))
def test_rejects_with_safe_errors(helper, raw):
    with pytest.raises(ValueError) as caught:
        helper.parse_issuer_fields(raw)
    assert str(caught.value) == 'Invalid issuer source'
    assert caught.value.__cause__ is None


def test_length_boundaries(helper):
    fields, _ = helper.parse_issuer_fields(json.dumps({'issuerCardInfo': {
        'issuer': 'a' * 256, 'issuerCountryCode': 'a' * 16}}))
    assert len(fields['issuer_name']) == 256


@pytest.mark.parametrize('raw', [None, '', '  ', '2026-11-20',
    '2026-11-20T12:34:56+08:00', '2026-11-20T12:34:56Z'])
def test_activation_preserves_source(helper, raw):
    assert helper.parse_activation_source(raw) == (raw if raw and raw.strip() else None)


@pytest.mark.parametrize('raw', ['DO_NOT_LEAK', '2026-02-30', 'x' * 65, 3,
    '2026-11-20T25:00:00', ' 2026-11-20'])
def test_activation_rejects_safely(helper, raw):
    with pytest.raises(ValueError, match='^Invalid activation source$'):
        helper.parse_activation_source(raw)

