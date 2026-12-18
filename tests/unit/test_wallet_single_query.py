"""Offline collector contracts: synthetic native observations and a stub importer only."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def wallet(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend('ops/local-validation')
    spec = importlib.util.spec_from_file_location(
        'wallet_single_query_collector', 'ops/local-validation/collect-source-facts.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    profile = {
        'view_id': 'SYNTHETIC_ORIGINAL_VIEW',
        'cli_params': {'merchant': 'merchant_id', 'from': 'start_date', 'to': 'end_date'},
        'fields': {'bill_id': 'bill_id', 'business_date': 'day', 'merchant_id': 'merchant'},
        'count_method': 'cli_native_scalar', 'collection_method': 'bounded_query_v1',
        'http_timeout_seconds': 60,
    }
    state = SimpleNamespace(module=module, profile=profile, total=2, rows=2, row_count=2,
                            ok=True, supported=True, error=None, calls=[], validations=[],
                            cap='2', extra=[], missing_csv=False, invalid_csv=False,
                            json_total=None, profile_name='wallet_daily')
    monkeypatch.setattr(module, 'collection_configuration', lambda *a: {
        'source_profiles': {}, 'validated_dimensions': {state.profile_name: profile}})
    monkeypatch.setattr(module, 'collection_progress', lambda *a: None)
    monkeypatch.setattr(module, 'EVIDENCE', tmp_path)
    monkeypatch.setattr(module, 'native_count_supported', lambda *a: state.supported)

    def observe(args, timeout, prefix, **kwargs):
        state.calls.append(('query', args, timeout, kwargs))
        target = Path(args[args.index('--output') + 1])
        if not state.missing_csv:
            target.write_text('bill_id,day,merchant\n' + ''.join(
                f'SYNTHETIC_{i},2026-11-19,SYNTHETIC_MERCHANT\n'
                for i in range(state.rows)), encoding='utf8')
            if state.invalid_csv:
                target.write_text('bill_id,day,merchant\nSYNTHETIC\n', encoding='utf8')
        response = {'ok': state.ok, 'data': {'rowCount': state.row_count}}
        if state.json_total is not None:
            response['data']['totalRows'] = state.json_total
        stderr = b''
        code = 0
        if state.error:
            code = 4
            stderr = b'upgrade notice\n' + json.dumps({
                'ok': False, 'error': state.error}).encode()
        result = subprocess.CompletedProcess(args, code, json.dumps(response).encode(), stderr)
        module.process_evidence(prefix, result.stdout, result.stderr, code, False)
        prefix.with_suffix('.native-count.json').write_text('{"timedout": false}', 'utf8')
        return result

    def validate(args, prefix, result, executable, **kwargs):
        state.validations.append(kwargs)
        if state.total is None:
            raise ValueError('No native total')
        return state.total, 'cli.native_getTotalRows.bounded_query_v3'

    def process(args, **kwargs):
        state.calls.append(('process', args, kwargs.get('timeout'), {}))
        # Block every non-native source process, and all unexpected commands.
        assert args[0] == sys.executable
        assert Path(args[1]).name == 'import-scoped-source-facts.py'
        return subprocess.CompletedProcess(args, 0, b'{"status":"committed","source_rows":2}', b'')

    monkeypatch.setitem(sys.modules, 'native_query_count', SimpleNamespace(
        observe_query=observe, validated_native_total=validate))
    monkeypatch.setattr(module.subprocess, 'run', process)

    def invoke():
        argv = ['collector', state.profile_name, '2026-11-19',
                '--merchant-id', 'SYNTHETIC_MERCHANT']
        if state.cap is not None:
            argv += ['--max-source-rows', state.cap]
        monkeypatch.setattr(sys, 'argv', argv + state.extra)
        return module.main()

    state.invoke = invoke
    state.root = tmp_path
    return state


def test_unsupported_native_never_falls_back_even_with_standard_totals(wallet, capsys):
    wallet.supported = False
    wallet.json_total = 2
    assert wallet.invoke() == 1
    assert wallet.calls == []
    assert json.loads(capsys.readouterr().out)['error_code'] == 'source_count_invalid'


@pytest.mark.parametrize('total,row_count,rows', [
    (3, 3, 3), (None, 2, 2), (2, 1, 2), (2, True, 2), (2, None, 2),
    (2, 2, 1), (2, 2, 3), (True, 1, 1), (-1, 0, 0), (float('inf'), 2, 2),
    (2**63, 2, 2), (0, 1, 1),
])
def test_unproven_or_incomplete_query_never_imports_or_retries(wallet, total, row_count, rows):
    wallet.total, wallet.row_count, wallet.rows = total, row_count, rows
    assert wallet.invoke() == 1
    assert [call[0] for call in wallet.calls] == ['query']


@pytest.mark.parametrize('fault', ['missing_csv', 'invalid_csv'])
def test_bad_csv_stops_before_import(wallet, fault):
    setattr(wallet, fault, True)
    assert wallet.invoke() == 1
    assert [call[0] for call in wallet.calls] == ['query']


def test_cli_timeout_preserves_error_parsing_and_never_retries(wallet, capsys):
    wallet.error = {'type': 'network', 'message':
                    'PRIVATE Client.Timeout exceeded while awaiting headers'}
    assert wallet.invoke() == 1
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['error_code'] == 'source_response_timeout'
    assert 'PRIVATE' not in json.dumps(outcome)
    assert [call[0] for call in wallet.calls] == ['query']
    assert wallet.validations == []


def test_failed_json_cannot_import(wallet):
    wallet.ok = False
    assert wallet.invoke() == 1
    assert [call[0] for call in wallet.calls] == ['query']


@pytest.mark.parametrize('cap', [None, '0', '1001'])
def test_opt_in_requires_bounded_explicit_cap(wallet, cap):
    wallet.cap = cap
    with pytest.raises(SystemExit) as failure:
        wallet.invoke()
    assert failure.value.code == 2
    assert wallet.calls == []


@pytest.mark.parametrize('timeout', [None, 30, True, '60'])
def test_opt_in_requires_exact_http_policy(wallet, timeout):
    wallet.profile['http_timeout_seconds'] = timeout
    with pytest.raises(SystemExit):
        wallet.invoke()
    assert wallet.calls == []


def test_opt_in_requires_single_day(wallet):
    wallet.extra = ['--end-date', '2026-11-20']
    with pytest.raises(SystemExit):
        wallet.invoke()
    assert wallet.calls == []


def test_other_profiles_cannot_enable_wallet_only_method(wallet):
    wallet.profile_name = 'merchant_summary'
    with pytest.raises(SystemExit):
        wallet.invoke()
    assert wallet.calls == []


def test_one_bounded_query_one_existing_import_and_canonical_copy(wallet, capsys):
    assert wallet.invoke() == 0
    assert [call[0] for call in wallet.calls] == ['query', 'process']
    _, query, timeout, options = wallet.calls[0]
    assert query[1:3] == ['businessView', 'query']
    assert query[query.index('--id') + 1] == 'SYNTHETIC_ORIGINAL_VIEW'
    assert [query[i + 1] for i, v in enumerate(query) if v == '--param'] == [
        'merchant=SYNTHETIC_MERCHANT', 'from=2026-11-19', 'to=2026-11-19']
    assert query[query.index('--limit') + 1] == '3'
    assert timeout == 180
    assert options == {'row_limit': 3, 'http_timeout_seconds': 60}
    assert wallet.validations == [{'row_limit': 3, 'http_timeout_seconds': 60}]
    _, importer, budget, _ = wallet.calls[1]
    assert budget == 120
    assert importer[2] == 'wallet_daily'
    canonical = Path(importer[3])
    assert canonical.name == '2026-11-19_2026-11-19.csv'
    assert canonical.read_bytes() == Path(query[query.index('--output') + 1]).read_bytes()
    assert importer[4:] == ['2026-11-19', '2', '--merchant', 'SYNTHETIC_MERCHANT']
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['source_count_basis'] == 'cli.native_getTotalRows.bounded_query_v3'
    assert outcome['scope'] == {'merchant_id': 'SYNTHETIC_MERCHANT'}
    evidence = json.loads(next(wallet.root.glob('*/*-count.json')).read_text())
    assert evidence['preview_limit'] == 3


def test_verified_zero_is_no_records(wallet, capsys):
    wallet.total = wallet.rows = wallet.row_count = 0
    assert wallet.invoke() == 0
    assert [call[0] for call in wallet.calls] == ['query']
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['status'] == 'no_records'
    assert outcome['source_rows'] == 0


def test_verified_zero_without_csv_is_no_records_and_never_imports(wallet, capsys):
    wallet.total = wallet.rows = wallet.row_count = 0
    wallet.missing_csv = True
    assert wallet.invoke() == 0
    assert [call[0] for call in wallet.calls] == ['query']
    assert wallet.validations == [{'row_limit': 3, 'http_timeout_seconds': 60}]
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['status'] == 'no_records'
    assert outcome['source_rows'] == 0
    assert outcome['source_count_basis'] == 'cli.native_getTotalRows.bounded_query_v3'
    assert outcome['null_counts'] is None
    assert outcome['zero_counts'] is None
    assert not list(wallet.root.glob('*/*.csv'))


@pytest.mark.parametrize('cap', ['1', '1000'])
def test_source_cap_boundaries_are_finite(wallet, cap):
    wallet.cap = cap
    wallet.total = wallet.rows = wallet.row_count = 1
    assert wallet.invoke() == 0
    query = wallet.calls[0][1]
    assert query[query.index('--limit') + 1] == ('2' if cap == '1' else '1001')


def test_json_total_cannot_override_native_total(wallet, capsys):
    wallet.json_total = 1
    assert wallet.invoke() == 1
    assert json.loads(capsys.readouterr().out)['error_code'] == 'source_count_conflict'
    assert [call[0] for call in wallet.calls] == ['query']


def test_legacy_native_observer_cannot_launch_opt_in_query(wallet, monkeypatch):
    def old_observer(args, timeout, prefix):
        pytest.fail('Legacy observer must not execute bounded query')

    monkeypatch.setattr(sys.modules['native_query_count'], 'observe_query', old_observer)
    assert wallet.invoke() == 1
    assert wallet.calls == []


def test_unsupported_timeout_policy_cannot_fall_back(wallet, monkeypatch):
    def unsupported(*args, **kwargs):
        raise ValueError('Unsupported synthetic executable')

    monkeypatch.setattr(sys.modules['native_query_count'], 'observe_query', unsupported)
    assert wallet.invoke() == 1
    assert wallet.calls == []


@pytest.mark.parametrize('error', [
    {'code': 'BUSINESSVIEW_IS_EDITING', 'message': 'PRIVATE'},
    {'type': 'business', 'message': 'PRIVATE'},
])
def test_cli_failure_never_validates_imports_or_retries(wallet, error):
    wallet.error = error
    assert wallet.invoke() == 1
    assert [call[0] for call in wallet.calls] == ['query']
    assert wallet.validations == []


def test_legacy_wallet_keeps_old_native_api_and_two_requests(wallet, monkeypatch):
    del wallet.profile['collection_method']
    calls = []

    def run(args, timeout, *, evidence=None, native_count=False):
        calls.append((args, timeout))
        if args[0] == sys.executable:
            return '{"status":"committed"}'
        Path(args[args.index('--output') + 1]).write_text('bill_id\nSYNTHETIC\n', 'utf8')
        return '{"ok":true,"data":{"rowCount":1}}'

    monkeypatch.setattr(wallet.module, 'run', run)
    monkeypatch.setattr(wallet.module, 'native_count_total', lambda a, e, r: (1, 'v2'))
    assert wallet.invoke() == 0
    assert [budget for _, budget in calls] == [90, 120, 120]
    assert calls[0][0][calls[0][0].index('--limit') + 1] == '1'
    assert calls[1][0][1:3] == ['businessView', 'export']
