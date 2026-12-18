"""Exercise budget/count event ordering using only a synthetic child debugger."""
import importlib.util
import io
import struct
import sys

import pytest


def setup(monkeypatch, events):
    loader = importlib.util.spec_from_file_location('budget_loop_helper', 'tests/unit/test_native_count_repeat_call.py')
    helper = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(helper)
    native, windows, _, process, observation = helper.setup_loop(monkeypatch, 1)

    class Kernel(helper.FakeKernel):
        def __init__(self):
            super().__init__(process, 1)
            self.events = [(3, None), *[(1, event) for event in events], (5, None)]
            self.client = 1000

        def WaitForDebugEvent(self, buffer, timeout):
            code, kind = self.events.pop(0)
            struct.pack_into('<III', buffer, 0, code, process.pid, helper.THREAD_ID)
            if code == 3:
                struct.pack_into('<QQQQ', buffer, 16, 0, 0, helper.THREAD_HANDLE, helper.BASE)
            elif code == 1:
                target = helper.BASE + (0x10 if kind == 'budget' else helper.RETURN_RVA)
                struct.pack_into('<I', buffer, 16, 0x80000004)
                struct.pack_into('<Q', buffer, 32, target)
                struct.pack_into('<Q', self.context, 248, target)
                struct.pack_into('<Q', self.context, 128, 30_000_000_000 if kind == 'budget' else 0)
                if kind == 'budget':
                    self.client += 8
                    struct.pack_into('<Q', self.context, 120, self.client)
                    assert struct.unpack_from('<Q', self.context, 80)[0] == target
                    assert struct.unpack_from('<Q', self.context, 112)[0] & 4
                else:
                    struct.pack_into('<Q', self.context, 120, 100)
            self.pending = code, kind
            return 1

    kernel = Kernel()
    process.kernel = kernel
    windows.kernel = kernel

    timeout_loader = importlib.util.spec_from_file_location(
        'native_http_timeout', 'ops/local-validation/native_http_timeout.py')
    timeout_module = importlib.util.module_from_spec(timeout_loader)
    timeout_loader.loader.exec_module(timeout_module)
    monkeypatch.setitem(sys.modules, 'native_http_timeout', timeout_module)
    observation['http_timeout'] = {'store_rva': 0x10, 'seconds': 60, 'capture_count': 0,
                                 'applied': False, 'before_count': False}
    return native, process, observation, kernel, helper


def run(native, observation, helper):
    return native._debug_query(['synthetic-cli', 'businessView', 'query', '--limit', '3'],
        10, io.BytesIO(), io.BytesIO(), helper.RETURN_RVA, observation)


def test_budget_is_applied_before_unchanged_count_capture(monkeypatch):
    native, process, observation, kernel, helper = setup(monkeypatch, ['budget', 'count'])
    assert run(native, observation, helper) == 0
    assert observation['http_timeout']['capture_count'] == 1
    assert observation['http_timeout']['before_count'] is True
    assert observation['capture_count'] == 1 and observation['native_total'] == 1
    assert kernel.memory_reads == [(123, 1), (200, 8)]
    assert not process.killed


@pytest.mark.parametrize('events', [['count'], ['budget'] * 5, ['budget', 'count', 'budget']])
def test_missing_duplicate_or_late_budget_is_rejected(monkeypatch, events):
    native, process, observation, _, helper = setup(monkeypatch, events)
    with pytest.raises(ValueError):
        run(native, observation, helper)
    assert process.killed and process.waited


def test_two_real_constructor_events_before_one_count_are_supported(monkeypatch):
    native, process, observation, _, helper = setup(monkeypatch, ['budget', 'budget', 'count'])
    assert run(native, observation, helper) == 0
    assert observation['http_timeout']['capture_count'] == 2
    assert len(observation['http_timeout']['captures']) == 2
    assert observation['capture_count'] == 1 and not process.killed
