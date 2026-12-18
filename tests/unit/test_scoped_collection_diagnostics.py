import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cardbi.collection.runtime import summarize


def load_module(monkeypatch, name, path):
    monkeypatch.syspath_prepend('ops/local-validation')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_count_reconciles_supported_locations_and_rejects_unproven_totals(monkeypatch):
    module = load_module(monkeypatch, 'source_reconcile_tests', 'ops/local-validation/scoped_source_reconcile.py')
    assert module.source_total({'ok':True,'data':{'totalRows':10,'rowCount':1}}) == (10,'data.totalRows')
    assert module.source_total({'ok':True,'data':{'rowCount':1},'meta':{'totalRows':10}}) == (10,'meta.totalRows')
    assert module.source_total({'ok':True,'data':{'totalRows':0,'rowCount':0}})[0] == 0
    for payload, code in [
        ({'ok':True,'data':{'rowCount':1}}, 'source_count_missing'),
        ({'ok':True,'data':{'totalRows':True}}, 'source_count_invalid'),
        ({'ok':True,'data':{'totalRows':1},'meta':{'totalRows':2}}, 'source_count_conflict'),
        ({'ok':True,'data':{'totalRows':0,'rowCount':1}}, 'source_count_conflict'),
    ]:
        with pytest.raises(module.SourceCountError) as failure:
            module.source_total(payload)
        assert failure.value.code == code


def test_collector_preserves_process_evidence_before_raising(monkeypatch,tmp_path):
    module = load_module(monkeypatch,'collector_diagnostics_tests','ops/local-validation/collect-source-facts.py')
    result = subprocess.CompletedProcess(['smartbiaic'],3,b'{"ok":false}',b'synthetic failure')
    monkeypatch.setattr(module.subprocess,'run',lambda *args,**kwargs:result)
    prefix=tmp_path/'count'
    with pytest.raises(RuntimeError):
        module.run(['smartbiaic','businessView','query'],10,evidence=prefix)
    assert prefix.with_suffix('.stdout.bin').read_bytes()==result.stdout
    assert prefix.with_suffix('.stderr.bin').read_bytes()==result.stderr
    assert json.loads(prefix.with_suffix('.process.json').read_text())['exit_code']==3


def test_count_failure_retains_specific_cause_and_evidence_reference():
    state,result=summarize(json.dumps({'status':'failed','stage':'count','error_code':'source_count_missing',
                                     'evidence_ref':'scoped-test-abc'}),1)
    assert state=='failed'
    assert result['error']=='source_count_missing'
    assert result['evidence_ref']=='scoped-test-abc'


def test_cli_view_editing_is_reported_without_leaking_server_message(monkeypatch, tmp_path):
    module = load_module(monkeypatch, 'collector_busy_tests', 'ops/local-validation/collect-source-facts.py')
    result = subprocess.CompletedProcess(['smartbiaic'], 1, b'', json.dumps({
        'ok': False, 'error': {'code': 'BUSINESSVIEW_IS_EDITING', 'message': 'PRIVATE_SERVER_DETAIL'},
    }).encode())
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: result)
    with pytest.raises(module.SourceCountError) as failure:
        module.run(['smartbiaic', 'businessView', 'query'], 10, evidence=tmp_path/'query')
    assert failure.value.code == 'source_view_busy'
    assert 'PRIVATE_SERVER_DETAIL' not in str(failure.value)
    state, result = summarize(json.dumps({'status':'failed','stage':'count',
        'error_code':'source_view_busy','evidence_ref':'scoped-busy'}), 1)
    assert state == 'needs_review'
    assert result['error'] == 'source_view_busy'


@pytest.mark.parametrize('warning', [b'', b'upgrade reminder\n', b'upgrade reminder\r\n'])
def test_response_timeout_with_cli_warning_keeps_specific_safe_cause(monkeypatch, tmp_path, warning):
    module = load_module(monkeypatch, 'collector_timeout_tests', 'ops/local-validation/collect-source-facts.py')
    error = json.dumps({'ok': False, 'error': {'type': 'network', 'message':
        'PRIVATE_SERVER/session=SECRET: context deadline exceeded '
        '(Client.Timeout exceeded while awaiting headers)'}}).encode()
    process = subprocess.CompletedProcess(['smartbiaic'], 4, b'', warning + error + b'\n')
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: process)
    prefix = tmp_path/'query'
    with pytest.raises(module.SourceCountError) as failure:
        module.run(['smartbiaic', 'businessView', 'query'], 90, evidence=prefix)
    assert failure.value.code == 'source_response_timeout'
    # The already-running backend also keeps exit-4 count/export failures quarantined.
    assert 'exited with code 4' in str(failure.value)
    assert 'PRIVATE_SERVER' not in str(failure.value)
    assert 'SECRET' not in str(failure.value)
    assert prefix.with_suffix('.stderr.bin').read_bytes() == process.stderr
    state, result = summarize(json.dumps({'status': 'failed', 'stage': 'count',
        'error_code': failure.value.code, 'evidence_ref': 'scoped-timeout'}), 1)
    assert state == 'needs_review'
    assert result['error'] == 'source_response_timeout'
    assert result['evidence_ref'] == 'scoped-timeout'
    assert result['stage'] == 'count'


def test_warning_before_view_busy_error_does_not_hide_busy_state(monkeypatch, tmp_path):
    module = load_module(monkeypatch, 'collector_warning_busy_tests', 'ops/local-validation/collect-source-facts.py')
    stderr = b'upgrade reminder\n' + json.dumps({'ok': False, 'error': {
        'code': 'BUSINESSVIEW_IS_EDITING', 'message': 'PRIVATE_DETAIL'}}).encode()
    process = subprocess.CompletedProcess(['smartbiaic'], 1, b'', stderr)
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: process)
    with pytest.raises(module.SourceCountError) as failure:
        module.run(['smartbiaic', 'businessView', 'query'], 90, evidence=tmp_path/'query')
    assert failure.value.code == 'source_view_busy'


def test_timeout_stops_before_export_and_import(monkeypatch, tmp_path, capsys):
    module = load_module(monkeypatch, 'collector_timeout_stop_tests', 'ops/local-validation/collect-source-facts.py')
    config = json.loads(Path('docs/operations/report-source-collection-config.json').read_text('utf8'))
    monkeypatch.setattr(module, 'collection_configuration', lambda *a: config)
    monkeypatch.setattr(module, 'EVIDENCE', tmp_path)
    monkeypatch.setattr(module, 'native_count_supported', lambda *a: False)
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 4, b'', b'upgrade reminder\n' + json.dumps({
            'ok': False, 'error': {'type': 'network', 'message':
                'Client.Timeout exceeded while awaiting headers'}}).encode())

    monkeypatch.setattr(module.subprocess, 'run', run)
    monkeypatch.setattr(sys, 'argv', ['collector', 'wallet_daily', '2026-10-23', '--merchant-id', 'SYNTHETIC'])
    assert module.main() == 1
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['error_code'] == 'source_response_timeout'
    assert outcome['stage'] == 'count'
    assert len(calls) == 1
    assert calls[0][1:3] == ['businessView', 'query']
    assert 'source_rows' not in outcome


def test_native_count_preserves_cli_http_timeout_instead_of_inventing_a_total(monkeypatch, tmp_path):
    module = load_module(monkeypatch, 'collector_native_timeout_tests', 'ops/local-validation/collect-source-facts.py')
    stderr = b'upgrade reminder\n' + json.dumps({'ok': False, 'error': {
        'type': 'network', 'message': 'Client.Timeout exceeded while awaiting headers'}}).encode()

    def observe(args, timeout, prefix):
        prefix.with_suffix('.native-count.json').write_text(json.dumps({
            'timedout': False, 'rpc_error': True, 'native_total': None}), 'utf8')
        return subprocess.CompletedProcess(args, 4, b'', stderr)

    monkeypatch.setitem(sys.modules, 'native_query_count', SimpleNamespace(observe_query=observe))
    with pytest.raises(module.SourceCountError) as failure:
        module.run(['smartbiaic', 'businessView', 'query'], 90,
                   evidence=tmp_path/'query', native_count=True)
    assert failure.value.code == 'source_response_timeout'


@pytest.mark.parametrize('stderr', [b'malformed error', json.dumps({'ok': False, 'error': {
    'type': 'network', 'message': 'dial tcp: connection refused'}}).encode(), json.dumps({
    'ok': False, 'error': {'type': 'business',
    'message': 'Client.Timeout exceeded while awaiting headers'}}).encode()])
def test_other_failures_are_not_mislabeled_as_a_response_timeout(monkeypatch, tmp_path, stderr):
    module = load_module(monkeypatch, 'collector_other_failure_tests', 'ops/local-validation/collect-source-facts.py')
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k:
        subprocess.CompletedProcess(['smartbiaic'], 4, b'', stderr))
    with pytest.raises(RuntimeError) as failure:
        module.run(['smartbiaic', 'businessView', 'query'], 90, evidence=tmp_path/'query')
    assert type(failure.value) is RuntimeError


def test_control_interrupt_reports_local_process_failure_without_asserting_source_idle():
    state, result = summarize('', 3221225786)
    assert state == 'needs_review'
    assert result['error'] == 'collector_interrupted'


def test_westward_bin_and_three_ds_source_is_enabled():
    definition=json.loads(Path('docs/operations/report-source-collection-config.json').read_text('utf8'))
    assert any(source['profile']=='card_orders' and source['scope']=={
        'institution_id':'101560001122','payment_channel_id':'1388',
    } for source in definition['backend_collection'])


def test_transaction_profiles_keep_standard_totals_while_wallet_uses_native_capability():
    definition = json.loads(Path('docs/operations/report-source-collection-config.json').read_text('utf8'))
    for profile in ('overseas_card_transactions', 'card_orders'):
        assert definition['source_profiles'][profile].get('count_method') is None
    assert definition['validated_dimensions']['wallet_daily']['count_method'] == 'cli_native_scalar'


def test_verified_native_zero_is_no_records_without_export(monkeypatch, tmp_path, capsys):
    module = load_module(monkeypatch, 'collector_native_zero_tests', 'ops/local-validation/collect-source-facts.py')
    definition = json.loads(Path('docs/operations/report-source-collection-config.json').read_text('utf8'))
    definition['source_profiles']['overseas_card_transactions']['count_method'] = 'cli_native_scalar'
    monkeypatch.setattr(module, 'collection_configuration', lambda *a: definition)
    monkeypatch.setattr(module, 'EVIDENCE', tmp_path)
    monkeypatch.setattr(module, 'native_count_supported', lambda *a: True)
    monkeypatch.setattr(module, 'native_count_total', lambda *a: (0, 'cli.native_getTotalRows'))
    calls = []

    def query(args, timeout, **kwargs):
        calls.append(args)
        assert kwargs['native_count'] is True
        return json.dumps({'ok': True, 'data': {'rowCount': 0}})

    monkeypatch.setattr(module, 'run', query)
    monkeypatch.setattr(sys, 'argv', ['collector', 'overseas_card_transactions', '2026-09-30',
        '--institution-id', '101560001122', '--payment-channel-id', '1389'])
    assert module.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'no_records'
    assert result['source_rows'] == 0
    assert result['source_count_basis'] == 'cli.native_getTotalRows'
    assert len(calls) == 1


def test_missing_total_preserves_bounded_preview_without_export_or_import(monkeypatch, tmp_path, capsys):
    module = load_module(monkeypatch, 'collector_missing_total_tests', 'ops/local-validation/collect-source-facts.py')
    calls = []

    def preview(args, timeout, **kwargs):
        calls.append(args)
        if '--output' in args:
            Path(args[args.index('--output') + 1]).write_text(
                'bill_id,amount\nSYNTHETIC,0.00\n', encoding='utf8')
        return json.dumps({'ok': True, 'data': {'rowCount': 1, 'format': 'csv'},
                           'meta': {'elapsed_ms': 8}})

    monkeypatch.setattr(module, 'EVIDENCE', tmp_path)
    monkeypatch.setattr(module, 'run', preview)
    monkeypatch.setattr(sys, 'argv', ['collector', 'wallet_daily', '2026-10-15', '--merchant-id', 'SYNTHETIC'])
    assert module.main() == 1
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['error_code'] == 'source_count_missing'
    assert len(calls) == 1  # Failed count must never lead to export, import, or retry.
    assert '--output' in calls[0]
    folder = tmp_path / outcome['evidence_ref']
    evidence = json.loads((folder / '2026-10-15_2026-10-15-count.json').read_text())
    assert evidence['source_total'] is None
    assert evidence['source_count_error'] == 'source_count_missing'
    assert evidence['preview']['parsed_rows'] == 1
    assert evidence['preview']['row_limit_exceeded'] is False
    assert evidence['preview']['sha256']
    assert 'SYNTHETIC' not in json.dumps(evidence)


def test_collector_uses_bound_native_total_without_rewriting_cli_payload(monkeypatch, tmp_path, capsys):
    module = load_module(monkeypatch, 'collector_native_total_tests', 'ops/local-validation/collect-source-facts.py')
    definition = json.loads(Path('docs/operations/report-source-collection-config.json').read_text('utf8'))
    definition['validated_dimensions']['wallet_daily']['count_method'] = 'cli_native_scalar'
    monkeypatch.setattr(module, 'collection_configuration', lambda *a: definition)
    monkeypatch.setattr(module, 'EVIDENCE', tmp_path)
    calls = []

    def run(args, timeout, **kwargs):
        calls.append(args)
        if args[0] == sys.executable:
            return json.dumps({'status': 'committed', 'database_rows': 1, 'inserted_rows': 1})
        Path(args[args.index('--output') + 1]).write_text('id,amount\nSYNTHETIC,0.00\n', 'utf8')
        return json.dumps({'ok': True, 'data': {'rowCount': 1}})

    def native_total(args, evidence, result):
        assert json.loads(result)['data'] == {'rowCount': 1}
        assert '商户编号=SYNTHETIC' in args
        return 1, 'cli.native_getTotalRows'

    monkeypatch.setattr(module, 'run', run)
    monkeypatch.setattr(module, 'native_count_total', native_total, raising=False)
    monkeypatch.setattr(module, 'native_count_supported', lambda *a: True, raising=False)
    monkeypatch.setattr(sys, 'argv', ['collector', 'wallet_daily', '2026-10-15', '--merchant-id', 'SYNTHETIC'])
    assert module.main() == 0
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['source_count_basis'] == 'cli.native_getTotalRows'
    assert len(calls) == 3


def test_conflicting_native_count_never_exports(monkeypatch, tmp_path, capsys):
    module = load_module(monkeypatch, 'collector_native_conflict_tests', 'ops/local-validation/collect-source-facts.py')
    definition = json.loads(Path('docs/operations/report-source-collection-config.json').read_text('utf8'))
    definition['validated_dimensions']['wallet_daily']['count_method'] = 'cli_native_scalar'
    monkeypatch.setattr(module, 'collection_configuration', lambda *a: definition)
    monkeypatch.setattr(module, 'EVIDENCE', tmp_path)
    calls = []

    def run(args, timeout, **kwargs):
        calls.append(args)
        return '{"ok":true,"data":{"rowCount":1,"totalRows":2}}'

    monkeypatch.setattr(module, 'run', run)
    monkeypatch.setattr(module, 'native_count_total', lambda *a: (1, 'cli.native_getTotalRows'), raising=False)
    monkeypatch.setattr(module, 'native_count_supported', lambda *a: True, raising=False)
    monkeypatch.setattr(sys, 'argv', ['collector', 'wallet_daily', '2026-10-15', '--merchant-id', 'SYNTHETIC'])
    assert module.main() == 1
    assert len(calls) == 1
    assert json.loads(capsys.readouterr().out)['error_code'] == 'source_count_conflict'


def test_unknown_cli_layout_can_use_explicit_standard_total(monkeypatch, tmp_path, capsys):
    module = load_module(monkeypatch, 'collector_new_cli_tests', 'ops/local-validation/collect-source-facts.py')
    definition = json.loads(Path('docs/operations/report-source-collection-config.json').read_text('utf8'))
    definition['validated_dimensions']['wallet_daily']['count_method'] = 'cli_native_scalar'
    monkeypatch.setattr(module, 'collection_configuration', lambda *a: definition)
    monkeypatch.setattr(module, 'EVIDENCE', tmp_path)
    monkeypatch.setattr(module, 'native_count_supported', lambda *a: False, raising=False)
    native_modes = []

    def count(args, timeout, **kwargs):
        native_modes.append(kwargs.get('native_count', False))
        return '{"ok":true,"data":{"totalRows":0,"rowCount":0}}'

    monkeypatch.setattr(module, 'run', count)
    monkeypatch.setattr(sys, 'argv', ['collector', 'wallet_daily', '2026-10-15', '--merchant-id', 'SYNTHETIC'])
    assert module.main() == 0
    assert native_modes == [False]
    assert json.loads(capsys.readouterr().out)['status'] == 'no_records'
