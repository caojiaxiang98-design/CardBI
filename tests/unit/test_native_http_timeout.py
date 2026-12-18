"""Offline PE/Go capability and AMD64 context tests; no CLI or OS debug calls."""

import ctypes as ct
import gc
import importlib.util
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import weakref

import pytest


ROOT = Path(__file__).resolve().parents[2]
DEFAULT = bytes.fromhex("48 ba 00 ac 23 fc 06 00 00 00")
SELECTION = bytes.fromhex("48 85 c9") + DEFAULT + bytes.fromhex("48 0f 44 ca 48 89 4c 24 28")
STORE = bytes.fromhex("48 8b 4c 24 28 48 89 48 28")
TAIL = bytes.fromhex("48 89 42 30")
CONSTRUCTOR = "smartbiaic/internal/transport.New"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def timeout(monkeypatch):
    native = load_module("native_query_count", "ops/local-validation/native_query_count.py")
    monkeypatch.setitem(sys.modules, "native_query_count", native)
    return load_module("native_http_timeout", "ops/local-validation/native_http_timeout.py")


def synthetic_pe(*, text_rva=0x1000, base=0x140000000, zero_text=False):
    helper = load_module("count_test_helpers", "tests/unit/test_native_query_count.py")
    data = helper.synthetic_pe()
    struct.pack_into("<I", data, 0x188 + 12, text_rva)
    struct.pack_into("<Q", data, 0x98 + 24, base)
    header, table = 0x900, 0xB00
    names = (
        b"smartbiaic/internal/orchestrate/base.(*Orchestrator).TotalDataRows\0"
        b"smartbiaic/internal/transport.(*Client).Call\0" + CONSTRUCTOR.encode() + b"\0"
    )
    data[header + 0x80 : header + 0x80 + len(names)] = names
    struct.pack_into(
        "<8Q", data, header + 8, 3, 0, 0 if zero_text else base + text_rva, 0x80, 0, 0, 0, 0x200
    )
    for index, (entry, name_offset) in enumerate(
        [
            (0, 0),
            (0x200, names.index(b"smartbiaic/internal/transport")),
            (0x300, names.index(CONSTRUCTOR.encode())),
        ]
    ):
        meta = 0x40 + index * 0x10
        struct.pack_into("<II", data, table + index * 8, entry, meta)
        struct.pack_into("<Ii", data, table + meta, entry, name_offset)
    struct.pack_into("<I", data, table + 24, 0x400)
    code = SELECTION + b"\x90" * 32 + STORE + b"\x90" * 16 + TAIL + b"\xc3"
    # The whole constructor must be mapped inside .text (raw 0x400..0x800).
    data[0x700:0x800] = code.ljust(0x100, b"\x90")
    return data, text_rva + 0x300 + len(SELECTION) + 32 + 5


@pytest.mark.parametrize(
    "text_rva,base,zero_text",
    [
        (0x1000, 0x140000000, False),
        (0x5000, 0x180000000, False),
        (0x9000, 0x180000000, True),
    ],
)
def test_locator_uses_mapped_relocated_constructor(timeout, text_rva, base, zero_text):
    data, expected = synthetic_pe(text_rva=text_rva, base=base, zero_text=zero_text)
    assert timeout.locate_http_timeout_store(bytes(data)) == expected


def test_locator_accepts_default_mov_before_test(timeout):
    data, expected = synthetic_pe()
    data[0x700:0x70D] = DEFAULT + bytes.fromhex("48 85 c9")
    assert timeout.locate_http_timeout_store(bytes(data)) == expected


@pytest.mark.parametrize(
    "mutation",
    [
        "default",
        "cmove",
        "test",
        "selected_slot",
        "store",
        "tail",
        "order",
        "duplicate_default",
        "duplicate_store",
        "duplicate_tail",
        "symbol",
        "duplicate_symbol",
        "duplicate_pclntab",
        "unmapped",
        "machine",
        "truncated",
    ],
)
def test_unsupported_or_ambiguous_image_rejected(timeout, mutation):
    data, _ = synthetic_pe()
    if mutation == "default":
        data[0x705] ^= 1
    elif mutation == "cmove":
        data[0x700 + SELECTION.index(bytes.fromhex("48 0f 44 ca")) + 2] = 0x45
    elif mutation == "test":
        data[0x702] = 0xD2
    elif mutation == "selected_slot":
        data[0x700 + len(SELECTION) - 1] = 0x30
    elif mutation in ("store", "tail"):
        pattern = STORE if mutation == "store" else TAIL
        at = data.index(pattern, 0x700)
        data[at + len(pattern) - 1] ^= 8
    elif mutation == "order":
        at = data.index(TAIL, 0x700)
        data[at : at + len(TAIL)] = b"\x90" * len(TAIL)
        data[0x700:0x704] = TAIL
    elif mutation.startswith("duplicate_") and mutation not in (
        "duplicate_pclntab",
        "duplicate_symbol",
    ):
        pattern = {"duplicate_default": DEFAULT, "duplicate_store": STORE, "duplicate_tail": TAIL}[
            mutation
        ]
        data[0x7D0 : 0x7D0 + len(pattern)] = pattern
    elif mutation == "symbol":
        data[data.index(CONSTRUCTOR.encode())] = ord("X")
    elif mutation == "duplicate_symbol":
        struct.pack_into("<Q", data, 0x908, 4)
        struct.pack_into("<II", data, 0xB18, 0x380, 0x70)
        struct.pack_into("<I", data, 0xB20, 0x400)
        struct.pack_into("<Ii", data, 0xB70, 0x380, data.index(CONSTRUCTOR.encode()) - 0x980)
    elif mutation == "duplicate_pclntab":
        data[0xD00:0x1000] = data[0x900:0xC00]
    elif mutation == "unmapped":
        struct.pack_into("<I", data, 0x188 + 8, 0x300)
    elif mutation == "machine":
        struct.pack_into("<H", data, 0x84, 0x14C)
    elif mutation == "truncated":
        data = data[:200]
    with pytest.raises(ValueError):
        timeout.locate_http_timeout_store(bytes(data))


@pytest.fixture
def context():
    holder = ct.create_string_buffer(1248)
    address = (ct.addressof(holder) + 15) & ~15
    value = (ct.c_ubyte * 1232).from_address(address)
    value[:] = bytes((i * 17 + 3) % 256 for i in range(1232))
    for offset, number in {
        72: 0x123456,
        80: 0,
        104: 2,
        112: 1 | (0xF << 20),
        120: 0xABCDEF,
        128: 30_000_000_000,
        248: 0x765432,
    }.items():
        struct.pack_into("<Q", value, offset, number)
    struct.pack_into("<I", value, 68, 0x202)
    writes = []

    def get_context(handle, flags):
        assert handle == 42 and flags == 0x100013
        return holder, address, value

    def set_context(handle, at):
        assert handle == 42 and at == address
        writes.append(bytes(value))
        return True

    windows = SimpleNamespace(
        context=get_context, kernel=SimpleNamespace(SetThreadContext=set_context)
    )
    return windows, value, writes


def test_arm_only_uses_dr1_preserving_entire_other_context(timeout, context):
    windows, value, writes = context
    expected = bytearray(value)
    struct.pack_into("<Q", expected, 80, 0x765432)
    old_dr7 = struct.unpack_from("<Q", expected, 112)[0]
    struct.pack_into("<Q", expected, 112, (old_dr7 & ~(0xF << 20)) | 4)
    assert timeout.arm_http_timeout(windows, 42, 0x765432) is None
    assert writes == [bytes(expected)]


@pytest.mark.parametrize("dr1,dr7", [(123, 1), (0, 5), (0, 9)])
def test_arm_rejects_occupied_dr1_without_writing(timeout, context, dr1, dr7):
    windows, value, writes = context
    struct.pack_into("<Q", value, 80, dr1)
    struct.pack_into("<Q", value, 112, dr7)
    before = bytes(value)
    with pytest.raises(ValueError):
        timeout.arm_http_timeout(windows, 42, 0x765432)
    assert bytes(value) == before and not writes


def test_apply_changes_only_timeout_and_resume_debug_state(timeout, context):
    windows, value, writes = context
    timeout.arm_http_timeout(windows, 42, 0x765432)
    writes.clear()
    expected = bytearray(value)
    struct.pack_into("<Q", expected, 128, 60_000_000_000)
    struct.pack_into("<Q", expected, 104, 0)
    struct.pack_into("<I", expected, 68, 0x10202)
    assert timeout.apply_http_timeout(windows, 42, 0x765432, 60) == {
        "original_seconds": 30,
        "seconds": 60,
        "capture_count": 1,
        "applied": True,
    }
    assert writes == [bytes(expected)]


def test_apply_keeps_dr1_armed_for_same_thread_second_constructor(timeout, context):
    windows, value, writes = context
    timeout.arm_http_timeout(windows, 42, 0x765432)
    dr7 = struct.unpack_from("<Q", value, 112)[0]
    for _ in range(2):
        # Model CPU clearing RF after resuming one instruction, then another
        # constructor reaching the same store with its original default.
        struct.pack_into("<I", value, 68, 0x202)
        struct.pack_into("<Q", value, 104, 2)
        struct.pack_into("<Q", value, 128, 30_000_000_000)
        timeout.apply_http_timeout(windows, 42, 0x765432, 60)
        assert struct.unpack_from("<Q", value, 72)[0] == 0x123456
        assert struct.unpack_from("<Q", value, 80)[0] == 0x765432
        assert struct.unpack_from("<Q", value, 112)[0] == dr7
        assert dr7 & 4 and not dr7 & (8 | (15 << 20))
        assert struct.unpack_from("<Q", value, 104)[0] == 0
        assert struct.unpack_from("<I", value, 68)[0] == 0x10202
        assert struct.unpack_from("<Q", value, 248)[0] == 0x765432
    # Receipts describe each capture. Aggregate duplicate/order rejection belongs
    # to the driver; this helper must keep later constructor calls observable.
    assert len(writes) == 3


@pytest.mark.parametrize("seconds", [True, False, 60.0, "60", 30, 0, -60, 61, None])
def test_only_exact_int_60_allowed(timeout, context, seconds):
    windows, value, writes = context
    before = bytes(value)
    with pytest.raises(ValueError):
        timeout.apply_http_timeout(windows, 42, 0x765432, seconds)
    assert bytes(value) == before and not writes


@pytest.mark.parametrize(
    "offset,number", [(128, 60_000_000_000), (128, 0), (248, 0x765433), (120, 0)]
)
def test_apply_rejects_wrong_context_without_writing(timeout, context, offset, number):
    windows, value, writes = context
    struct.pack_into("<Q", value, offset, number)
    before = bytes(value)
    with pytest.raises(ValueError):
        timeout.apply_http_timeout(windows, 42, 0x765432, 60)
    assert bytes(value) == before and not writes


@pytest.mark.parametrize("operation", ["arm", "apply"])
def test_context_write_failure_is_not_success(timeout, context, operation):
    windows, _, _ = context
    windows.kernel.SetThreadContext = lambda handle, at: False
    with pytest.raises(OSError):
        if operation == "arm":
            timeout.arm_http_timeout(windows, 42, 0x765432)
        else:
            timeout.apply_http_timeout(windows, 42, 0x765432, 60)


@pytest.mark.parametrize("operation", ["arm", "apply"])
def test_context_allocation_owner_survives_until_kernel_write(timeout, operation):
    owners = []

    def get_context(handle, flags):
        holder = ct.create_string_buffer(1248)
        owners.append(weakref.ref(holder))
        address = (ct.addressof(holder) + 15) & ~15
        value = (ct.c_ubyte * 1232).from_address(address)
        struct.pack_into("<Q", value, 120, 123)
        struct.pack_into("<Q", value, 128, 30_000_000_000)
        struct.pack_into("<Q", value, 248, 0x765432)
        return holder, address, value

    def set_context(handle, address):
        gc.collect()
        assert owners[-1]() is not None
        return True

    windows = SimpleNamespace(
        context=get_context, kernel=SimpleNamespace(SetThreadContext=set_context)
    )
    if operation == "arm":
        timeout.arm_http_timeout(windows, 42, 0x765432)
    else:
        timeout.apply_http_timeout(windows, 42, 0x765432, 60)


@pytest.mark.parametrize("target", [True, 0, -1, 2**64, 1.5, "123"])
def test_invalid_target_rejected_without_context_write(timeout, context, target):
    windows, value, writes = context
    before = bytes(value)
    with pytest.raises(ValueError):
        timeout.arm_http_timeout(windows, 42, target)
    with pytest.raises(ValueError):
        timeout.apply_http_timeout(windows, 42, target, 60)
    assert bytes(value) == before and not writes
