"""Executor failure evidence is retained privately without leaking diagnostics through API."""
import hashlib
import json
import os
from types import SimpleNamespace

from cardbi.collection.runtime import Collector


def test_executor_retains_exit_status_and_private_stderr(monkeypatch, tmp_path):
    config = tmp_path / 'config.json'
    config.write_text('{}', encoding='utf8')
    queue = SimpleNamespace(engine=SimpleNamespace(url=SimpleNamespace(database='synthetic')))
    collector = Collector(queue, tmp_path, config, 'synthetic-dsn', 'synthetic-account')
    monkeypatch.setattr(collector, '_assert_lease', lambda *a: None)

    class Child:
        pid = 4242
        returncode = 3221225477

        def __init__(self, *args, **kwargs):
            if os.name == 'nt':
                assert kwargs['creationflags'] == 0x08000200
            kwargs['stderr'].write(b'SYNTHETIC_PRIVATE_DIAGNOSTIC')

        def __enter__(self): return self
        def __exit__(self, *a): return False
        def communicate(self, timeout): return '', None
        def poll(self): return self.returncode

    monkeypatch.setattr('cardbi.collection.runtime.subprocess.Popen', Child)
    state, result = collector._run({'id': 'a'*32,
        'config_digest': hashlib.sha256(config.read_bytes()).hexdigest(),
        'parameters': {'profile':'card_orders','start_date':'2026-10-23',
                       'end_date':'2026-10-23','max_source_rows':25000,'scope':{}}}, None)
    assert state == 'needs_review'
    assert result['exit_code'] == 3221225477
    folder = tmp_path/'raw/local-validation/console-runtime/evidence'/result['executor_evidence_ref']
    assert (folder/'stderr.bin').read_bytes() == b'SYNTHETIC_PRIVATE_DIAGNOSTIC'
    assert json.loads((folder/'process.json').read_text())['exit_code'] == 3221225477
    assert json.loads((folder/'process.json').read_text())['pid'] == 4242
    assert 'SYNTHETIC_PRIVATE_DIAGNOSTIC' not in json.dumps(result)
