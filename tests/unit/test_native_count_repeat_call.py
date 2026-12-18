"""Exercise the real debug loop with synthetic same-thread hardware events only."""

import ctypes as ct
import importlib.util
import io
import struct

import pytest


BASE = 0x1000
RETURN_RVA = 0x20
TARGET = BASE + RETURN_RVA
THREAD_HANDLE = 77
THREAD_ID = 7


class FakeProcess:
    pid = 4242
    _handle = 99

    def __init__(self):
        self.returncode = None
        self.killed = False
        self.waited = False
        self.kernel = None

    def kill(self):
        self.killed = True
        self.returncode = 1
        self.kernel.events = [(5, None)]

    def wait(self, timeout):
        self.waited = True
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class FakeKernel:
    def __init__(self, process, calls):
        self.process = process
        self.events = [(3, None), *[(1, call) for call in range(1, calls + 1)], (5, None)]
        self.pending = None
        self.context = bytearray(1232)
        struct.pack_into('<I', self.context, 68, 0x202)
        struct.pack_into('<Q', self.context, 120, 100)  # Synthetic Go int64 type.
        struct.pack_into('<Q', self.context, 144, 200)  # Synthetic boxed scalar.
        struct.pack_into('<Q', self.context, 248, TARGET)
        self.delivered_calls = []
        self.skipped_calls = []
        self.resumes = []
        self.memory_reads = []
        self.detached = False

    def WaitForDebugEvent(self, buffer, timeout):
        while self.events:
            code, call = self.events.pop(0)
            if code == 1:
                dr0 = struct.unpack_from('<Q', self.context, 72)[0]
                dr7 = struct.unpack_from('<Q', self.context, 112)[0]
                if dr0 != TARGET or not dr7 & 1:
                    self.skipped_calls.append(call)
                    continue
                self.delivered_calls.append(call)
                struct.pack_into('<Q', self.context, 104, 1)  # DR6 B0.
            struct.pack_into('<III', buffer, 0, code, self.process.pid, THREAD_ID)
            if code == 3:
                struct.pack_into('<QQQQ', buffer, 16, 0, 0, THREAD_HANDLE, BASE)
            elif code == 1:
                struct.pack_into('<I', buffer, 16, 0x80000004)
                struct.pack_into('<Q', buffer, 32, TARGET)
            self.pending = (code, call)
            return 1
        raise AssertionError('Unexpected debug wait after synthetic process exit')

    def ContinueDebugEvent(self, pid, tid, status):
        assert (pid, tid) == (self.process.pid, THREAD_ID)
        if self.pending[0] == 1 and not self.process.killed:
            self.resumes.append(bytes(self.context))
            flags = struct.unpack_from('<I', self.context, 68)[0]
            armed = struct.unpack_from('<Q', self.context, 112)[0] & 1
            if armed and not flags & 0x10000:
                # Without RF, the same instruction traps again before it can execute.
                self.events.insert(0, self.pending)
            else:
                # CPU consumes RF after the instruction. A later call is a new event.
                struct.pack_into('<I', self.context, 68, flags & ~0x10000)
        self.pending = None
        return 1

    def GetThreadContext(self, handle, address):
        assert handle == THREAD_HANDLE
        flags = ct.c_uint32.from_address(address + 48).value
        ct.memmove(address, bytes(self.context), len(self.context))
        ct.c_uint32.from_address(address + 48).value = flags
        return 1

    def SetThreadContext(self, handle, address):
        assert handle == THREAD_HANDLE
        incoming = ct.string_at(address, 1232)
        flags = struct.unpack_from('<I', incoming, 48)[0]
        if flags & 0x10:
            self.context[72:120] = incoming[72:120]
        if flags & 1:
            self.context[68:72] = incoming[68:72]
            self.context[248:256] = incoming[248:256]
        if flags & 2:
            self.context[120:248] = incoming[120:248]
        return 1

    def ReadProcessMemory(self, handle, pointer, output, length, size):
        assert handle == self.process._handle
        assert 1 <= length <= 20
        memory = {123: bytes([6]), 200: struct.pack('<q', 1)}
        payload = memory[pointer]
        assert len(payload) == length
        self.memory_reads.append((pointer, length))
        ct.memmove(output, payload, length)
        ct.cast(size, ct.POINTER(ct.c_size_t))[0] = length
        return 1

    def CloseHandle(self, handle):
        return 1

    def DebugActiveProcessStop(self, pid):
        assert pid == self.process.pid
        self.detached = True
        return 1


def setup_loop(monkeypatch, calls):
    spec = importlib.util.spec_from_file_location(
        'native_repeat_call_tests', 'ops/local-validation/native_query_count.py'
    )
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    process = FakeProcess()
    kernel = FakeKernel(process, calls)
    process.kernel = kernel
    windows = native._Windows.__new__(native._Windows)
    windows.kernel = kernel
    monkeypatch.setattr(native, '_Windows', lambda: windows)
    monkeypatch.setattr(native.subprocess, 'Popen', lambda *args, **kwargs: process)
    observation = {'capture_count': 0, 'rpc_error': None, 'native_total': None}
    return native, windows, kernel, process, observation


def run_loop(native, observation):
    return native._debug_query(
        ['synthetic-cli', 'businessView', 'query', '--limit', '1'],
        10, io.BytesIO(), io.BytesIO(), RETURN_RVA, observation,
    )


def test_second_same_thread_count_traps_and_rejects(monkeypatch):
    native, _, kernel, process, observation = setup_loop(monkeypatch, calls=2)
    with pytest.raises(ValueError, match='Multiple native count observations'):
        run_loop(native, observation)
    assert kernel.delivered_calls == [1, 2]
    assert kernel.skipped_calls == []
    assert observation['capture_count'] == 2
    assert process.killed and process.waited
    assert observation['exit'] == 1
    assert not kernel.detached


def test_rf_is_consumed_once_and_single_call_exits_cleanly(monkeypatch):
    native, _, kernel, process, observation = setup_loop(monkeypatch, calls=1)
    assert run_loop(native, observation) == 0
    assert kernel.delivered_calls == [1]
    assert observation['capture_count'] == 1
    assert observation['native_total'] == 1
    resumed = kernel.resumes[0]
    assert struct.unpack_from('<I', resumed, 68)[0] == 0x10202
    assert struct.unpack_from('<I', kernel.context, 68)[0] == 0x202
    assert struct.unpack_from('<Q', resumed, 72)[0] == TARGET
    assert struct.unpack_from('<Q', resumed, 112)[0] == 1
    assert struct.unpack_from('<Q', resumed, 104)[0] == 0
    assert resumed[120:248] == kernel.context[120:248]
    assert struct.unpack_from('<Q', resumed, 248)[0] == TARGET
    assert kernel.memory_reads == [(123, 1), (200, 8)]
    assert process.waited and not process.killed


def test_rpc_error_is_preserved_while_cli_finishes_its_own_error_response(monkeypatch):
    native, _, kernel, process, observation = setup_loop(monkeypatch, calls=1)
    struct.pack_into('<Q', kernel.context, 128, 999)  # Synthetic non-null Go error interface.
    assert run_loop(native, observation) == 0
    assert observation['rpc_error'] is True
    assert observation['native_total'] is None
    assert observation['observation_error'] == 'rpc_failed'
    assert not process.killed
    assert kernel.memory_reads == []


def test_fake_kernel_exposes_old_clear_dr0_blind_spot(monkeypatch):
    native, windows, kernel, _, observation = setup_loop(monkeypatch, calls=2)
    monkeypatch.setattr(windows, 'resume_count', lambda handle: windows.breakpoint(handle, 0))
    assert run_loop(native, observation) == 0
    assert kernel.delivered_calls == [1]
    assert kernel.skipped_calls == [2]
    assert observation['capture_count'] == 1
