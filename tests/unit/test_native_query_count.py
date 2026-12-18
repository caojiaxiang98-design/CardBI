"""Synthetic scalar, PE capability and persisted-proof checks; no live CLI requests."""

import hashlib
import importlib.util
import json
import struct
import subprocess

import pytest


@pytest.fixture
def native():
    spec = importlib.util.spec_from_file_location(
        "native_query_count", "ops/local-validation/native_query_count.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("value", [0, 1, 5693, "0", "1", "14403"])
def test_strict_native_count(native, value):
    assert native.strict_native_total(value) == int(value)


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        -1,
        10**12,
        9223372036854775807,
        "9223372036854775807",
        1.0,
        "1.0",
        "1e3",
        "-1",
        "",
        None,
    ],
)
def test_unknown_invalid_and_sentinel_counts_rejected(native, value):
    with pytest.raises(ValueError):
        native.strict_native_total(value)


def synthetic_pe():
    image = bytearray(0x1600)
    image[:2] = b"MZ"
    struct.pack_into("<I", image, 0x3C, 0x80)
    image[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HH", image, 0x84, 0x8664, 2)
    struct.pack_into("<H", image, 0x94, 0xF0)
    struct.pack_into("<H", image, 0x98, 0x20B)
    struct.pack_into("<Q", image, 0x98 + 24, 0x140000000)
    struct.pack_into("<I", image, 0x98 + 56, 0x4000)
    for offset, name, rva, raw, size, flags in (
        (0x188, b".text", 0x1000, 0x400, 0x400, 0x60000020),
        (0x1B0, b".rdata", 0x2000, 0x800, 0xE00, 0x40000040),
    ):
        image[offset : offset + len(name)] = name
        struct.pack_into("<IIII", image, offset + 8, size, rva, size, raw)
        struct.pack_into("<I", image, offset + 36, flags)
    image[0x800:0x813] = b"ClientReportService"
    image[0x820:0x82C] = b"getTotalRows"
    code = b"\x48\x8d\x3d" + struct.pack("<i", 0x2000 - 0x1007) + b"\xbe\x13\x00\x00\x00"
    code += b"\x4c\x8d\x05" + struct.pack("<i", 0x2020 - 0x1013) + b"\x41\xb9\x0c\x00\x00\x00"
    code += b"\xe8" + struct.pack("<i", 0x1200 - 0x101E) + b"\x48\x85\xc9\x75\x03\x31\xc0\xc3"
    image[0x400 : 0x400 + len(code)] = code
    image[0x600] = 0xC3
    start = 0x900
    image[start : start + 8] = b"\xf1\xff\xff\xff\x00\x00\x01\x08"
    struct.pack_into("<8Q", image, start + 8, 2, 0, 0x140001000, 0x80, 0, 0, 0, 0x200)
    names = (
        b"smartbiaic/internal/orchestrate/base.(*Orchestrator).TotalDataRows\0"
        b"smartbiaic/internal/transport.(*Client).Call\0"
    )
    image[start + 0x80 : start + 0x80 + len(names)] = names
    table = start + 0x200
    struct.pack_into("<II", image, table, 0, 0x40)
    struct.pack_into("<II", image, table + 8, 0x200, 0x50)
    struct.pack_into("<I", image, table + 16, 0x210)
    struct.pack_into("<Ii", image, table + 0x40, 0, 0)
    struct.pack_into(
        "<Ii", image, table + 0x50, 0x200, names.index(b"smartbiaic/internal/transport")
    )
    return image


def test_dynamic_go_call_location(native):
    assert native.locate_count_return(bytes(synthetic_pe())) == 0x101E


def test_pe_relocation_zero_text_start(native):
    data = synthetic_pe()
    struct.pack_into("<Q", data, 0x900 + 24, 0)
    assert native.locate_count_return(bytes(data)) == 0x101E


def test_unknown_nonzero_text_start_rejected(native):
    data = synthetic_pe()
    struct.pack_into("<Q", data, 0x900 + 24, 0x140001001)
    with pytest.raises(ValueError):
        native.locate_count_return(bytes(data))


@pytest.mark.parametrize(
    "mutation", ["literal", "next_instruction", "callee", "machine", "pclntab", "truncated"]
)
def test_unknown_binary_layout_fails_closed(native, mutation):
    data = synthetic_pe()
    if mutation == "literal":
        data[0x800] = ord("X")
    if mutation == "next_instruction":
        data[0x41E] = 0x90
    if mutation == "callee":
        struct.pack_into("<i", data, 0x41A, 0)
    if mutation == "machine":
        struct.pack_into("<H", data, 0x84, 0x14C)
    if mutation == "pclntab":
        data[0x900] = 0
    if mutation == "truncated":
        data = data[:200]
    with pytest.raises(ValueError):
        native.locate_count_return(bytes(data))


@pytest.fixture
def proof(native, tmp_path):
    exe = tmp_path / "synthetic.exe"
    exe.write_bytes(synthetic_pe())
    args = [str(exe), "businessView", "query", "--id", "synthetic-view", "--limit", "1"]
    result = subprocess.CompletedProcess(args, 0, b'{"ok":true,"data":{"rowCount":1}}', b"")
    prefix = tmp_path / "count"
    meta = dict(
        schema=native.SCHEMA,
        cli_sha256=hashlib.sha256(exe.read_bytes()).hexdigest(),
        arg_digest=native.argument_digest(args),
        pid=1234,
        exit=0,
        timedout=False,
        rpc_error=False,
        native_total=1,
        method=native.METHOD,
        capture_count=1,
        observation_error=None,
        stdout_sha256=hashlib.sha256(result.stdout).hexdigest(),
        stderr_sha256=hashlib.sha256(result.stderr).hexdigest(),
    )
    process = dict(
        pid=meta['pid'],
        cli_sha256=meta['cli_sha256'],
        arg_digest=meta['arg_digest'],
        exit_code=0,
        timed_out=False,
        stdout_sha256=meta["stdout_sha256"],
        stderr_sha256=meta["stderr_sha256"],
    )
    prefix.with_suffix(".stdout.bin").write_bytes(result.stdout)
    prefix.with_suffix(".stderr.bin").write_bytes(result.stderr)
    prefix.with_suffix(".process.json").write_text(json.dumps(process))
    prefix.with_suffix(".native-count.json").write_text(json.dumps(meta))
    return args, prefix, result, exe, meta


def test_bound_proof_accepts_omitted_json_total(native, proof):
    args, prefix, result, exe, _ = proof
    assert native.validated_native_total(args, prefix, result, exe) == (
        1,
        "cli.native_getTotalRows",
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("schema", "unknown"),
        ("cli_sha256", "wrong"),
        ("arg_digest", "wrong"),
        ("pid", 0),
        ("exit", 1),
        ("timedout", True),
        ("rpc_error", True),
        ("native_total", 9223372036854775807),
        ("capture_count", 0),
        ("capture_count", 2),
        ("method", "other"),
        ("observation_error", "unknown_type"),
    ],
)
def test_untrusted_proof_rejected(native, proof, key, value):
    args, prefix, result, exe, meta = proof
    meta[key] = value
    prefix.with_suffix(".native-count.json").write_text(json.dumps(meta))
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, exe)


def test_original_json_total_cannot_conflict(native, proof):
    args, prefix, result, exe, meta = proof
    result.stdout = b'{"ok":true,"data":{"rowCount":1,"totalRows":2}}'
    meta["stdout_sha256"] = hashlib.sha256(result.stdout).hexdigest()
    prefix.with_suffix(".stdout.bin").write_bytes(result.stdout)
    prefix.with_suffix(".native-count.json").write_text(json.dumps(meta))
    process = json.loads(prefix.with_suffix(".process.json").read_text())
    process["stdout_sha256"] = meta["stdout_sha256"]
    prefix.with_suffix(".process.json").write_text(json.dumps(process))
    with pytest.raises(ValueError, match="conflict"):
        native.validated_native_total(args, prefix, result, exe)


def test_changed_arguments_or_binary_rejected(native, proof):
    args, prefix, result, exe, _ = proof
    with pytest.raises(ValueError):
        native.validated_native_total([*args, "--param", "day=other"], prefix, result, exe)
    exe.write_bytes(b"changed")
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, exe)


def test_no_observation_file_rejected(native, proof):
    args, prefix, result, exe, _ = proof
    prefix.with_suffix(".native-count.json").unlink()
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, exe)


@pytest.mark.parametrize(
    ("kind", "raw", "expected"),
    [
        (24, b"0", 0),
        (24, b"1", 1),
        (24, b"5693", 5693),
        (6, struct.pack("<q", 1), 1),
        (14, struct.pack("<d", 1.0), 1),
    ],
)
def test_read_only_scalar_decoding(native, kind, raw, expected):
    values = {
        123: bytes([kind]),
        200: struct.pack("<QQ", 300, len(raw)) if kind == 24 else raw,
        300: raw,
    }

    def memory(pointer, length):
        assert 1 <= length <= 20
        assert len(values[pointer]) == length
        return values[pointer]

    assert native.decode_count_scalar(100, 200, memory) == expected


@pytest.mark.parametrize(
    ("kind", "raw"),
    [
        (24, b"9223372036854775807"),
        (24, b"1.2"),
        (24, b"invalid"),
        (1, b"\x01"),
        (14, struct.pack("<d", float("nan"))),
        (14, struct.pack("<d", 1.2)),
    ],
)
def test_scalar_sentinel_unknown_kind_and_fraction_rejected(native, kind, raw):
    values = {
        123: bytes([kind]),
        200: struct.pack("<QQ", 300, len(raw)) if kind == 24 else raw,
        300: raw,
    }
    with pytest.raises(ValueError):
        native.decode_count_scalar(100, 200, lambda p, n: values[p][:n])


def test_timeout_is_persisted_without_command_or_account(native, proof, monkeypatch, tmp_path):
    args, _, _, _, _ = proof
    args = [*args, "--account-key", "synthetic-account"]

    def timeout(arguments, seconds, output, error, rva, observation):
        observation.update(pid=1234, exit=-1)
        raise TimeoutError

    monkeypatch.setattr(native, "_debug_query", timeout)
    prefix = tmp_path / "timeout"
    result = native.observe_query(args, 1, prefix)
    meta = json.loads(prefix.with_suffix(".native-count.json").read_text())
    assert meta["timedout"] and result.returncode == -1
    assert "synthetic-account" not in json.dumps(meta)
    assert str(tmp_path) not in json.dumps(meta)
    assert prefix.with_suffix(".process.json").is_file()


def test_debug_register_write_does_not_change_control_or_business_registers(native):
    windows = native._Windows.__new__(native._Windows)
    holder = native.ct.create_string_buffer(1248)
    address = (native.ct.addressof(holder) + 15) & ~15
    value = (native.ct.c_ubyte * 1232).from_address(address)
    struct.pack_into("<I", value, 68, 0x202)
    struct.pack_into("<Q", value, 120, 0x1234)
    struct.pack_into("<Q", value, 248, 0x5678)
    windows.context = lambda handle, flags: (holder, address, value)

    class Kernel:
        def SetThreadContext(self, handle, at):
            assert at == address
            assert struct.unpack_from("<I", value, 48)[0] in (0, 0x100010)
            return True

    windows.kernel = Kernel()
    windows.breakpoint(1, 0x9999)
    assert struct.unpack_from("<6Q", value, 72) == (0x9999, 0, 0, 0, 0, 1)
    windows.breakpoint(1, 0)
    assert struct.unpack_from("<I", value, 68)[0] == 0x202
    assert struct.unpack_from("<Q", value, 120)[0] == 0x1234
    assert struct.unpack_from("<Q", value, 248)[0] == 0x5678


def test_pid_must_match_separate_process_record(native, proof):
    args, prefix, result, exe, meta = proof
    meta['pid'] += 1
    prefix.with_suffix('.native-count.json').write_text(json.dumps(meta))
    with pytest.raises(ValueError):
        native.validated_native_total(args, prefix, result, exe)


@pytest.mark.parametrize('extra', [['--limit=0'], ['--limit=1'], ['--', '--limit', '1']])
def test_mixed_limit_or_positional_override_rejected(native, extra):
    with pytest.raises(ValueError):
        native._query_arguments(['smartbiaic', 'businessView', 'query', '--limit', '1', *extra])


def test_count_breakpoint_remains_armed_for_later_calls(native):
    windows = native._Windows.__new__(native._Windows)
    assert hasattr(windows, 'resume_count')
    holder = native.ct.create_string_buffer(1248)
    address = (native.ct.addressof(holder) + 15) & ~15
    value = (native.ct.c_ubyte * 1232).from_address(address)
    struct.pack_into('<6Q', value, 72, 0x9999, 0, 0, 0, 1, 1)
    struct.pack_into('<I', value, 68, 0x202)
    struct.pack_into('<Q', value, 120, 1234)
    struct.pack_into('<Q', value, 248, 0x9999)
    windows.context = lambda handle, flags: (holder, address, value)

    class Kernel:
        def SetThreadContext(self, handle, at):
            assert at == address
            return True

    windows.kernel = Kernel()
    windows.resume_count(1)
    assert struct.unpack_from('<Q', value, 72)[0] == 0x9999
    assert struct.unpack_from('<Q', value, 112)[0] == 1
    assert struct.unpack_from('<Q', value, 104)[0] == 0
    assert struct.unpack_from('<I', value, 68)[0] == 0x10202
    assert struct.unpack_from('<Q', value, 120)[0] == 1234
    assert struct.unpack_from('<Q', value, 248)[0] == 0x9999
