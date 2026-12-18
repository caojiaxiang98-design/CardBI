"""Synthetic bound-query proofs; no CLI, source data, or network requests."""
import hashlib
import importlib.util
import json
import subprocess

import pytest


def load_native(monkeypatch):
    monkeypatch.syspath_prepend('ops/local-validation')
    spec = importlib.util.spec_from_file_location('native_bounded_tests', 'ops/local-validation/native_query_count.py')
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    return native


def make_proof(native, tmp_path, total=2, limit=3):
    helper = importlib.util.spec_from_file_location('native_synthetic_helper', 'tests/unit/test_native_http_timeout.py')
    module = importlib.util.module_from_spec(helper)
    helper.loader.exec_module(module)
    executable = tmp_path/'synthetic.exe'
    image, store_rva = module.synthetic_pe()
    executable.write_bytes(image)
    args = [str(executable), 'businessView', 'query', '--id', 'SYNTHETIC', '--limit', str(limit)]
    result = subprocess.CompletedProcess(args, 0, json.dumps({
        'ok': True, 'data': {'rowCount': min(total, limit)}}).encode(), b'')
    policy = {'original_seconds': 30, 'seconds': 60, 'capture_count': 1,
              'applied': True, 'before_count': True, 'store_rva': store_rva,
              'captures': [{'original_seconds': 30, 'seconds': 60, 'capture_count': 1, 'applied': True}]}
    events = [{'budget_state': 'original', 'different_client': False}]
    proof = dict(schema='cardbi.cli.native-query-count.v3',
        cli_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
        arg_digest=native.argument_digest(args), pid=1234, exit=0, timedout=False,
        rpc_error=False, native_total=total, method=native.METHOD, capture_count=1,
        observation_error=None, query_limit=limit, http_timeout=policy, http_timeout_events=events,
        stdout_sha256=hashlib.sha256(result.stdout).hexdigest(),
        stderr_sha256=hashlib.sha256(result.stderr).hexdigest())
    process = dict(pid=1234, cli_sha256=proof['cli_sha256'], arg_digest=proof['arg_digest'],
        exit_code=0, timed_out=False, query_limit=limit, http_timeout=json.loads(json.dumps(policy)),
        http_timeout_events=[dict(event) for event in events],
        stdout_sha256=proof['stdout_sha256'], stderr_sha256=proof['stderr_sha256'])
    prefix = tmp_path/'count'
    prefix.with_suffix('.native-count.json').write_text(json.dumps(proof))
    prefix.with_suffix('.process.json').write_text(json.dumps(process))
    prefix.with_suffix('.stdout.bin').write_bytes(result.stdout)
    prefix.with_suffix('.stderr.bin').write_bytes(result.stderr)
    return args, prefix, result, executable, proof, process


def test_legacy_single_row_contract_still_rejects_other_limits(monkeypatch):
    native = load_native(monkeypatch)
    with pytest.raises(ValueError):
        native._query_arguments(['smartbiaic', 'businessView', 'query', '--limit', '3'])
    assert native._query_arguments(['smartbiaic', 'businessView', 'query', '--limit', '3'], row_limit=3)


@pytest.mark.parametrize('limit', [0, -1, True, 1002, '3'])
def test_bounded_query_rejects_invalid_or_excessive_limit(monkeypatch, limit):
    native = load_native(monkeypatch)
    with pytest.raises(ValueError):
        native._query_arguments(['smartbiaic', 'businessView', 'query', '--limit', str(limit)], row_limit=limit)


def test_bound_query_accepts_finite_total_with_applied_budget(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, _, _ = make_proof(native, tmp_path)
    assert native.validated_native_total(args, prefix, result, executable,
        row_limit=3, http_timeout_seconds=60) == (2, 'cli.native_getTotalRows.bounded_query_v3')


@pytest.mark.parametrize(('key','value'), [
    ('original_seconds', 0), ('seconds', 120), ('capture_count', 0), ('capture_count', 2),
    ('applied', False), ('before_count', False), ('store_rva', 0),
])
def test_policy_must_be_applied_once_before_original_count(monkeypatch, tmp_path, key, value):
    native = load_native(monkeypatch)
    args, prefix, result, executable, proof, process = make_proof(native, tmp_path)
    proof['http_timeout'][key] = value
    process['http_timeout'][key] = value
    prefix.with_suffix('.native-count.json').write_text(json.dumps(proof))
    prefix.with_suffix('.process.json').write_text(json.dumps(process))
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, executable,
            row_limit=3, http_timeout_seconds=60)


def test_failed_rpc_is_rejected_even_with_budget_receipt(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, proof, _ = make_proof(native, tmp_path)
    proof['rpc_error'] = True
    prefix.with_suffix('.native-count.json').write_text(json.dumps(proof))
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, executable,
            row_limit=3, http_timeout_seconds=60)


def test_v3_cannot_be_accepted_as_legacy_v2(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, _, _ = make_proof(native, tmp_path, limit=1)
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, executable)


def test_process_policy_and_limit_must_match_observation(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, _, process = make_proof(native, tmp_path)
    process['http_timeout']['seconds'] = 30
    prefix.with_suffix('.process.json').write_text(json.dumps(process))
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, executable,
            row_limit=3, http_timeout_seconds=60)


def test_two_distinct_http_clients_have_separate_bound_receipts(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, proof, process = make_proof(native, tmp_path)
    proof['http_timeout']['capture_count'] = 2
    proof['http_timeout']['captures'].append(dict(proof['http_timeout']['captures'][0]))
    proof['http_timeout_events'].append({'budget_state': 'original', 'different_client': True})
    process['http_timeout'] = json.loads(json.dumps(proof['http_timeout']))
    process['http_timeout_events'] = list(proof['http_timeout_events'])
    prefix.with_suffix('.native-count.json').write_text(json.dumps(proof))
    prefix.with_suffix('.process.json').write_text(json.dumps(process))
    assert native.validated_native_total(args, prefix, result, executable,
        row_limit=3, http_timeout_seconds=60)[0] == 2


def test_timeout_budget_remains_finite_and_narrow(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, _, _ = make_proof(native, tmp_path)
    for budget in (None, 0, True, 120):
        with pytest.raises(ValueError):
            native.validated_native_total(args, prefix, result, executable,
                row_limit=3, http_timeout_seconds=budget)


def write_changed_stream(prefix, result, proof, process, data):
    result.stdout = json.dumps({'ok': True, 'data': data['data'], **data.get('extra', {})}).encode()
    digest = hashlib.sha256(result.stdout).hexdigest()
    proof['stdout_sha256'] = process['stdout_sha256'] = digest
    prefix.with_suffix('.stdout.bin').write_bytes(result.stdout)
    prefix.with_suffix('.native-count.json').write_text(json.dumps(proof))
    prefix.with_suffix('.process.json').write_text(json.dumps(process))


def test_recorded_store_must_match_current_executable_constructor(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, proof, process = make_proof(native, tmp_path)
    proof['http_timeout']['store_rva'] = process['http_timeout']['store_rva'] = 1
    prefix.with_suffix('.native-count.json').write_text(json.dumps(proof))
    prefix.with_suffix('.process.json').write_text(json.dumps(process))
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, executable, row_limit=3, http_timeout_seconds=60)


def test_unsupported_current_constructor_is_not_an_accepted_budget_proof(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, proof, process = make_proof(native, tmp_path)
    image = bytearray(executable.read_bytes())
    image[0x705] ^= 1
    executable.write_bytes(image)
    proof['cli_sha256'] = process['cli_sha256'] = hashlib.sha256(image).hexdigest()
    prefix.with_suffix('.native-count.json').write_text(json.dumps(proof))
    prefix.with_suffix('.process.json').write_text(json.dumps(process))
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, executable, row_limit=3, http_timeout_seconds=60)


def test_bounded_proof_requires_explicit_cli_row_count(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, proof, process = make_proof(native, tmp_path)
    write_changed_stream(prefix, result, proof, process, {'data': {'rows': [{}, {}]}})
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, executable, row_limit=3, http_timeout_seconds=60)


def test_meta_total_must_not_conflict_with_bounded_native_count(monkeypatch, tmp_path):
    native = load_native(monkeypatch)
    args, prefix, result, executable, proof, process = make_proof(native, tmp_path)
    write_changed_stream(prefix, result, proof, process,
        {'data': {'rowCount': 2}, 'extra': {'meta': {'totalRows': 20}}})
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, executable, row_limit=3, http_timeout_seconds=60)
