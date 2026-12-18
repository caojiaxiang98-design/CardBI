"""Observe a scalar count from our own unmodified Windows CLI query process."""

from collections.abc import Callable, Sequence
import ctypes as ct
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import time
from typing import Any

SCHEMA = "cardbi.cli.native-query-count.v2"
BOUNDED_SCHEMA = "cardbi.cli.native-query-count.v3"
METHOD = "ClientReportService.getTotalRows"
COUNT_FUNCTION = "smartbiaic/internal/orchestrate/base.(*Orchestrator).TotalDataRows"
CALL_FUNCTION = "smartbiaic/internal/transport.(*Client).Call"
ROOT = Path(__file__).resolve().parents[2]


def strict_native_total(value: Any) -> int:
    if isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,19})", value):
        value = int(value)
    if type(value) is not int or not 0 <= value < 10**12:
        raise ValueError("Invalid or unknown native count")
    return value


def argument_digest(args: Sequence[str]) -> str:
    return hashlib.sha256(
        json.dumps(list(args), ensure_ascii=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()


class _Image:
    def __init__(self, data: bytes):
        self.data = data
        if data[:2] != b"MZ":
            raise ValueError("Unsupported PE image")
        pe = self.unpack("<I", 0x3C)[0]
        if self.read(pe, 4) != b"PE\0\0":
            raise ValueError("Unsupported PE signature")
        machine, count = self.unpack("<HH", pe + 4)
        optional_size = self.unpack("<H", pe + 20)[0]
        optional = pe + 24
        if machine != 0x8664 or optional_size < 112 or not 1 <= count <= 96:
            raise ValueError("Unsupported PE architecture")
        if self.unpack("<H", optional)[0] != 0x20B:
            raise ValueError("Unsupported PE optional header")
        self.base = self.unpack("<Q", optional + 24)[0]
        self.sections: list[tuple[int, int, int, bytes]] = []
        for index in range(count):
            entry = optional + optional_size + index * 40
            name = self.read(entry, 8).rstrip(b"\0")
            virtual_size, rva, raw_size, raw = self.unpack("<IIII", entry + 8)
            self.read(raw, raw_size)
            self.sections.append((rva, min(virtual_size, raw_size), raw, name))

    def read(self, offset: int, size: int) -> bytes:
        if offset < 0 or size < 0 or offset + size > len(self.data):
            raise ValueError("Truncated PE or Go metadata")
        return self.data[offset : offset + size]

    def unpack(self, fmt: str, offset: int) -> tuple[Any, ...]:
        return struct.unpack(fmt, self.read(offset, struct.calcsize(fmt)))

    def offset(self, rva: int, size: int = 1) -> int:
        for start, length, raw, _ in self.sections:
            if start <= rva and rva + size <= start + length:
                return raw + rva - start
        raise ValueError("Address outside mapped PE sections")


def _go_functions(image: _Image, header: int) -> dict[str, tuple[int, bytes]]:
    nfunc, _, text, names, _, _, _, pcln = image.unpack("<8Q", header + 8)
    text_sections = [rva for rva, _, _, name in image.sections if name == b".text"]
    if (
        len(text_sections) != 1
        or text not in (0, image.base + text_sections[0])
        or not 1 <= nfunc <= 500000
    ):
        raise ValueError("Unsupported Go text layout")
    text = image.base + text_sections[0]
    table = header + pcln
    image.read(table, nfunc * 8 + 4)
    functions = {}
    previous = -1
    for index in range(nfunc):
        entry, meta = image.unpack("<II", table + index * 8)
        end = image.unpack("<I", table + (index + 1) * 8)[0]
        if entry <= previous or end <= entry:
            raise ValueError("Invalid Go function boundaries")
        previous = entry
        stored_entry, name_offset = image.unpack("<Ii", table + meta)
        if stored_entry != entry or name_offset < 0:
            raise ValueError("Invalid Go function metadata")
        start = header + names + name_offset
        terminator = image.data.find(b"\0", start, min(start + 4096, len(image.data)))
        if start < header or terminator < start:
            raise ValueError("Invalid Go symbol name")
        name = image.read(start, terminator - start).decode("utf-8", errors="strict")
        if name in (COUNT_FUNCTION, CALL_FUNCTION):
            if name in functions:
                raise ValueError("Ambiguous Go symbol")
            rva = text - image.base + entry
            functions[name] = (rva, image.read(image.offset(rva, end - entry), end - entry))
    if set(functions) != {COUNT_FUNCTION, CALL_FUNCTION}:
        raise ValueError("Required Go symbols are missing")
    return functions


def locate_count_return(data: bytes) -> int:
    """Recognize the narrow reviewed amd64 Go call sequence, or reject the image."""
    image = _Image(data)
    magic = b"\xf1\xff\xff\xff\x00\x00\x01\x08"
    headers = []
    position = 0
    while (position := data.find(magic, position)) >= 0:
        try:
            headers.append(_go_functions(image, position))
        except ValueError, UnicodeError:
            pass
        position += len(magic)
    if len(headers) != 1:
        raise ValueError("Unknown or ambiguous Go pclntab layout")
    functions = headers[0]
    rva, code = functions[COUNT_FUNCTION]
    # Register roles and immediate string lengths are part of the checked ABI capability.
    pattern = (
        rb"\x48\x8d\x3d(.{4})\xbe\x13\x00\x00\x00"
        rb"\x4c\x8d\x05(.{4})\x41\xb9\x0c\x00\x00\x00"
        rb"\xe8(.{4})\x48\x85\xc9"
    )
    matches = []
    for match in re.finditer(pattern, code, re.DOTALL):
        start = rva + match.start()
        service = start + 7 + struct.unpack("<i", match[1])[0]
        method = start + 19 + struct.unpack("<i", match[2])[0]
        target = start + 30 + struct.unpack("<i", match[3])[0]
        if (
            image.read(image.offset(service, 19), 19) == b"ClientReportService"
            and image.read(image.offset(method, 12), 12) == b"getTotalRows"
            and target == functions[CALL_FUNCTION][0]
        ):
            matches.append(start + 30)
    if len(matches) != 1:
        raise ValueError("Unknown or ambiguous native count call layout")
    return matches[0]


def decode_count_scalar(
    type_pointer: int, data_pointer: int, memory: Callable[[int, int], bytes]
) -> int:
    if not type_pointer or not data_pointer:
        raise ValueError("Missing native count scalar")
    kind = memory(type_pointer + 23, 1)[0] & 31
    if kind == 24:
        pointer, length = struct.unpack("<QQ", memory(data_pointer, 16))
        if not pointer or not 1 <= length <= 20:
            raise ValueError("Invalid native count string length")
        return strict_native_total(memory(pointer, length).decode("ascii", errors="strict"))
    if kind in (2, 6):
        return strict_native_total(struct.unpack("<q", memory(data_pointer, 8))[0])
    if kind == 14:
        number = struct.unpack("<d", memory(data_pointer, 8))[0]
        if not math.isfinite(number) or not number.is_integer():
            raise ValueError("Native count is not an integer")
        return strict_native_total(int(number))
    raise ValueError("Unknown native count scalar type")


def _query_arguments(args: Sequence[str], *, row_limit: int = 1) -> list[str]:
    if type(row_limit) is not int or not 1 <= row_limit <= 1001:
        raise ValueError('Native query limit must be a bounded positive integer')
    arguments = list(args)
    if len(arguments) < 3 or arguments[1:3] != ["businessView", "query"]:
        raise ValueError("Native count observation accepts only a CLI businessView query")
    if '--' in arguments or any(value.startswith('--limit=') for value in arguments):
        raise ValueError('Native count query cannot override its single-row limit')
    if arguments.count("--limit") != 1:
        raise ValueError("Native count query requires an explicit limit of one")
    index = arguments.index("--limit")
    if index + 1 >= len(arguments) or arguments[index + 1] != str(row_limit):
        raise ValueError("Native count query does not match the approved row limit")
    return arguments


def _executable(value: str | Path) -> Path:
    resolved = shutil.which(str(value))
    path = Path(resolved) if resolved else Path(value)
    if not path.is_file():
        raise ValueError("CLI executable is unavailable")
    return path.resolve()


class _Windows:
    def __init__(self) -> None:
        if os.name != "nt" or ct.sizeof(ct.c_void_p) != 8:
            raise ValueError("Native observation requires Windows amd64")
        self.kernel = ct.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "WaitForDebugEvent": ([ct.c_void_p, ct.c_uint32], ct.c_int),
            "ContinueDebugEvent": ([ct.c_uint32, ct.c_uint32, ct.c_uint32], ct.c_int),
            "GetThreadContext": ([ct.c_void_p, ct.c_void_p], ct.c_int),
            "SetThreadContext": ([ct.c_void_p, ct.c_void_p], ct.c_int),
            "ReadProcessMemory": (
                [ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.POINTER(ct.c_size_t)],
                ct.c_int,
            ),
            "CloseHandle": ([ct.c_void_p], ct.c_int),
            "DebugActiveProcessStop": ([ct.c_uint32], ct.c_int),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = arguments, result

    def context(self, handle: int, flags: int) -> tuple[Any, int, Any]:
        holder = ct.create_string_buffer(1248)
        address = (ct.addressof(holder) + 15) & ~15
        value = (ct.c_ubyte * 1232).from_address(address)
        struct.pack_into("<I", value, 48, flags)
        if not self.kernel.GetThreadContext(handle, address):
            raise OSError("Cannot read own CLI thread context")
        return holder, address, value

    def breakpoint(self, handle: int, target: int) -> None:
        holder, address, value = self.context(handle, 0x100010)
        # Only DR0 is armed; no software breakpoint, RIP, TF or RF changes.
        struct.pack_into("<QQQQQQ", value, 72, target, 0, 0, 0, 0, 1 if target else 0)
        if not self.kernel.SetThreadContext(handle, address):
            raise OSError("Cannot set own CLI hardware breakpoint")

    def resume_count(self, handle: int) -> None:
        holder, address, value = self.context(handle, 0x100011)
        # RF resumes the trapped instruction once while leaving DR0 armed for future calls.
        # RIP and all business registers remain unchanged.
        struct.pack_into('<Q', value, 104, 0)
        struct.pack_into('<I', value, 68, struct.unpack_from('<I', value, 68)[0] | 0x10000)
        if not self.kernel.SetThreadContext(handle, address):
            raise OSError('Cannot resume own CLI count observation')

    def memory(self, process: Any, pointer: int, length: int) -> bytes:
        if not pointer or length not in range(1, 21):
            raise ValueError("Invalid scalar memory range")
        output = ct.create_string_buffer(length)
        size = ct.c_size_t()
        if (
            not self.kernel.ReadProcessMemory(
                process._handle, pointer, output, length, ct.byref(size)
            )
            or size.value != length
        ):
            raise ValueError("Cannot read native count scalar")
        return output.raw


def _debug_query(
    args: list[str],
    timeout: float,
    output: Any,
    error: Any,
    return_rva: int,
    observation: dict[str, Any],
) -> int:
    windows = _Windows()
    kernel = windows.kernel
    env = dict(os.environ)
    for name in (
        "CARDBI_SCOPED_INGESTION_DSN",
        "CARDBI_COLLECTION_PROGRESS_FILE",
        "CARDBI_COLLECTION_CONFIG_FILE",
    ):
        env.pop(name, None)
    process = subprocess.Popen(
        args,
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=error,
        creationflags=0x2 | 0x08000000,
        env=env,
    )
    observation["pid"] = process.pid
    handles: dict[int, int] = {}
    base = None
    exited = False
    pending = None
    deadline = time.monotonic() + timeout
    timeout_policy = observation.get('http_timeout')
    timeout_rva = timeout_policy['store_rva'] if timeout_policy is not None else None
    timeout_clients: set[int] = set()
    if timeout_policy is not None:
        from native_http_timeout import arm_http_timeout, apply_http_timeout
    try:
        while not exited:
            if time.monotonic() >= deadline:
                observation["timedout"] = True
                raise TimeoutError("Native query observation timed out")
            event = ct.create_string_buffer(176)
            if not kernel.WaitForDebugEvent(event, 100):
                if ct.get_last_error() in (0, 121):
                    continue
                raise OSError("Cannot wait for own CLI debug event")
            code, pid, tid = struct.unpack_from("<III", event)
            pending = (pid, tid)
            if pid != process.pid:
                raise ValueError("Unexpected debug process identity")
            data = event.raw[16:]
            status = 0x10002
            if code == 3:
                file_handle, _, thread_handle, base = struct.unpack_from("<QQQQ", data)
                if file_handle:
                    kernel.CloseHandle(file_handle)
                handles[tid] = thread_handle
                windows.breakpoint(thread_handle, base + return_rva)
                if timeout_rva is not None:
                    arm_http_timeout(windows, thread_handle, base + timeout_rva)
            elif code == 2:
                if base is None:
                    raise ValueError("Missing own CLI image base")
                thread_handle = struct.unpack_from("<Q", data)[0]
                handles[tid] = thread_handle
                windows.breakpoint(thread_handle, base + return_rva)
                if timeout_rva is not None:
                    arm_http_timeout(windows, thread_handle, base + timeout_rva)
            elif code == 4:
                # Windows releases debug thread handles on ContinueDebugEvent for exit.
                handles.pop(tid, None)
            elif code == 6:
                file_handle = struct.unpack_from("<Q", data)[0]
                if file_handle:
                    kernel.CloseHandle(file_handle)
            elif code == 1:
                exception = struct.unpack_from("<I", data)[0]
                at = struct.unpack_from("<Q", data, 16)[0]
                if (exception == 0x80000004 and base is not None and timeout_rva is not None
                        and at == base + timeout_rva):
                    context_owner, _, timeout_context = windows.context(handles[tid], 0x100013)
                    client_pointer = struct.unpack_from('<Q', timeout_context, 120)[0]
                    selected_budget = struct.unpack_from('<Q', timeout_context, 128)[0]
                    observation.setdefault('http_timeout_events', []).append(dict(
                        budget_state=('original' if selected_budget == 30_000_000_000 else
                                      'already_applied' if selected_budget == 60_000_000_000 else 'unexpected'),
                        different_client=bool(timeout_clients) and client_pointer not in timeout_clients,
                    ))
                    if (timeout_policy['capture_count'] >= 4 or observation['capture_count'] != 0
                            or client_pointer in timeout_clients or selected_budget != 30_000_000_000):
                        raise ValueError('Unexpected repeated or late HTTP timeout construction')
                    receipt = apply_http_timeout(windows, handles[tid], at, timeout_policy['seconds'])
                    timeout_clients.add(client_pointer)
                    timeout_policy.setdefault('captures', []).append(receipt)
                    timeout_policy.update(original_seconds=30, applied=True,
                                          capture_count=len(timeout_clients))
                elif exception == 0x80000004 and base is not None and at == base + return_rva:
                    if timeout_policy is not None:
                        if (not 1 <= timeout_policy['capture_count'] <= 4
                                or timeout_policy.get('applied') is not True):
                            raise ValueError('HTTP timeout policy was not applied before the source count')
                        timeout_policy['before_count'] = True
                    holder, _, value = windows.context(handles[tid], 0x100013)
                    if struct.unpack_from("<Q", value, 248)[0] != at:
                        raise ValueError("Unexpected native count instruction pointer")
                    observation["capture_count"] += 1
                    if observation["capture_count"] != 1:
                        raise ValueError("Multiple native count observations")
                    observation["rpc_error"] = struct.unpack_from("<Q", value, 128)[0] != 0
                    if observation["rpc_error"]:
                        # Preserve the CLI's own error response; a failed RPC never supplies a count.
                        observation['observation_error'] = 'rpc_failed'
                        observation['native_total'] = None
                    else:
                        observation["native_total"] = decode_count_scalar(
                            struct.unpack_from("<Q", value, 120)[0],
                            struct.unpack_from("<Q", value, 144)[0],
                            lambda pointer, length: windows.memory(process, pointer, length),
                        )
                    windows.resume_count(handles[tid])
                elif exception != 0x80000003:
                    status = 0x80010001
                    observation["observation_error"] = "unexpected_exception"
            elif code == 5:
                exited = True
                handles.clear()
            if not kernel.ContinueDebugEvent(pid, tid, status):
                raise OSError("Cannot continue own CLI debug event")
            pending = None
        return process.wait(timeout=5)
    finally:
        if not exited:
            process.kill()
            if pending is not None:
                kernel.ContinueDebugEvent(*pending, 0x80010001)
            cleanup_deadline = time.monotonic() + 5
            while not exited and time.monotonic() < cleanup_deadline:
                event = ct.create_string_buffer(176)
                if not kernel.WaitForDebugEvent(event, 100):
                    continue
                code, pid, tid = struct.unpack_from("<III", event)
                if pid != process.pid:
                    break
                if code in (3, 6):
                    handle = struct.unpack_from("<Q", event, 16)[0]
                    if handle:
                        kernel.CloseHandle(handle)
                exited = code == 5
                kernel.ContinueDebugEvent(pid, tid, 0x10002)
            if not exited:
                kernel.DebugActiveProcessStop(process.pid)
            process.wait(timeout=5)
        observation["exit"] = process.returncode
        # Exit debug events close the process/thread debug handles; Popen owns a separate handle.
        handles.clear()


def observe_query(
    args: Sequence[str], timeout: float, evidence: Path, *,
    row_limit: int = 1, http_timeout_seconds: int | None = None,
) -> subprocess.CompletedProcess[bytes]:
    arguments = _query_arguments(args, row_limit=row_limit)
    bounded = _bounded_policy(row_limit, http_timeout_seconds)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Native query timeout must be positive")
    executable = _executable(arguments[0])
    image = executable.read_bytes()
    digest = hashlib.sha256(image).hexdigest()
    prefix = Path(evidence)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    suffixes = (".stdout.bin", ".stderr.bin", ".process.json", ".native-count.json")
    if any(prefix.with_suffix(s).exists() for s in suffixes):
        raise ValueError("Native query evidence already exists")
    observation: dict[str, Any] = dict(
        schema=BOUNDED_SCHEMA if bounded else SCHEMA,
        cli_sha256=digest,
        arg_digest=argument_digest(arguments),
        pid=None,
        exit=None,
        timedout=False,
        rpc_error=None,
        native_total=None,
        method=METHOD,
        capture_count=0,
        observation_error=None,
    )
    if bounded:
        from native_http_timeout import locate_http_timeout_store
        observation.update(query_limit=row_limit, http_timeout=dict(
            original_seconds=30, seconds=http_timeout_seconds, applied=False,
            capture_count=0, captures=[], before_count=False, store_rva=locate_http_timeout_store(image)))
    try:
        with (
            prefix.with_suffix(".stdout.bin").open("xb") as output,
            prefix.with_suffix(".stderr.bin").open("xb") as error,
        ):
            return_rva = locate_count_return(image)
            launched = [str(executable), *arguments[1:]]
            _debug_query(launched, timeout, output, error, return_rva, observation)
        if hashlib.sha256(executable.read_bytes()).hexdigest() != digest:
            raise ValueError("CLI image changed during observation")
    except TimeoutError:
        observation["timedout"] = True
        observation["observation_error"] = "timeout"
    except Exception:
        observation["observation_error"] = "observation_failed"
        raise ValueError("Native query observation failed") from None
    finally:
        stdout = prefix.with_suffix(".stdout.bin").read_bytes()
        stderr = prefix.with_suffix(".stderr.bin").read_bytes()
        observation.update(
            stdout_sha256=hashlib.sha256(stdout).hexdigest(),
            stderr_sha256=hashlib.sha256(stderr).hexdigest(),
        )
        process_policy = ({'query_limit': row_limit, 'http_timeout': observation['http_timeout'],
                           'http_timeout_events': observation.get('http_timeout_events', [])}
                          if bounded else {})
        prefix.with_suffix(".process.json").write_text(
            json.dumps(
                dict(
                    pid=observation['pid'],
                    cli_sha256=observation['cli_sha256'],
                    arg_digest=observation['arg_digest'],
                    exit_code=observation["exit"],
                    timed_out=observation["timedout"],
                    stdout_sha256=observation["stdout_sha256"],
                    stderr_sha256=observation["stderr_sha256"],
                    **process_policy,
                )
            ),
            "utf-8",
        )
        prefix.with_suffix(".native-count.json").write_text(json.dumps(observation), "utf-8")
    return subprocess.CompletedProcess(
        arguments, observation["exit"] if observation["exit"] is not None else -1, stdout, stderr
    )


def validated_native_total(
    args: Sequence[str],
    evidence: Path,
    result: subprocess.CompletedProcess[bytes],
    executable: str | Path,
    *, row_limit: int = 1, http_timeout_seconds: int | None = None,
) -> tuple[int, str]:
    arguments = _query_arguments(args, row_limit=row_limit)
    bounded = _bounded_policy(row_limit, http_timeout_seconds)
    prefix = Path(evidence)
    try:
        proof = json.loads(prefix.with_suffix(".native-count.json").read_text("utf-8"))
        process = json.loads(prefix.with_suffix(".process.json").read_text("utf-8"))
        stdout = prefix.with_suffix(".stdout.bin").read_bytes()
        stderr = prefix.with_suffix(".stderr.bin").read_bytes()
        executable_bytes = _executable(executable).read_bytes()
        actual_sha = hashlib.sha256(executable_bytes).hexdigest()
    except OSError, ValueError, TypeError:
        raise ValueError("Missing or invalid native count evidence") from None
    if (
        not isinstance(proof, dict)
        or not isinstance(process, dict)
        or proof.get("schema") != (BOUNDED_SCHEMA if bounded else SCHEMA)
        or proof.get("method") != METHOD
        or proof.get("cli_sha256") != actual_sha
        or proof.get("arg_digest") != argument_digest(arguments)
        or type(proof.get("pid")) is not int
        or proof["pid"] <= 0
        or type(process.get('pid')) is not int
        or process['pid'] != proof['pid']
        or process.get('cli_sha256') != proof['cli_sha256']
        or process.get('arg_digest') != proof['arg_digest']
        or type(proof.get("exit")) is not int
        or proof["exit"] != 0
        or proof.get("timedout") is not False
        or proof.get("rpc_error") is not False
        or type(proof.get("capture_count")) is not int
        or proof["capture_count"] != 1
        or proof.get("observation_error") is not None
        or result.returncode != 0
        or list(result.args) != arguments
        or result.stdout != stdout
        or result.stderr != stderr
    ):
        raise ValueError("Native count evidence binding failed")
    if bounded:
        from native_http_timeout import locate_http_timeout_store
        expected_store = locate_http_timeout_store(executable_bytes)
        _validate_timeout_proof(proof, process, row_limit, http_timeout_seconds, expected_store)
    elif 'http_timeout' in proof or 'http_timeout' in process:
        raise ValueError('A runtime timeout policy cannot be accepted as unmodified observation')
    for field, payload in (("stdout_sha256", stdout), ("stderr_sha256", stderr)):
        if (
            proof.get(field) != hashlib.sha256(payload).hexdigest()
            or process.get(field) != proof[field]
        ):
            raise ValueError("Native count stream binding failed")
    if process.get("exit_code") != 0 or process.get("timed_out") is not False:
        raise ValueError("Native query process did not complete")
    total = strict_native_total(proof.get("native_total"))
    try:
        response = json.loads(stdout.decode("utf-8-sig"))
    except ValueError, UnicodeError:
        raise ValueError("Invalid native query JSON") from None
    if (
        not isinstance(response, dict)
        or response.get("ok") is not True
        or not isinstance(response.get("data"), dict)
    ):
        raise ValueError("Native query was not successful")
    data = response["data"]
    if "totalRows" in data and strict_native_total(data["totalRows"]) != total:
        raise ValueError("Native and JSON totals conflict")
    meta = response.get('meta')
    if (bounded and isinstance(meta, dict) and 'totalRows' in meta
            and strict_native_total(meta['totalRows']) != total):
        raise ValueError('Native and JSON meta totals conflict')
    row_count = data.get("rowCount")
    if not bounded and row_count is None and isinstance(data.get("rows"), list):
        row_count = len(data["rows"])
    if type(row_count) is not int or row_count != min(row_limit, total):
        raise ValueError("Native query preview and total conflict")
    return total, ("cli.native_getTotalRows.bounded_query_v3" if bounded else "cli.native_getTotalRows")


def _bounded_policy(row_limit: int, seconds: int | None) -> bool:
    if seconds is None and row_limit == 1:
        return False
    if type(seconds) is not int or seconds != 60:
        raise ValueError('Bounded queries require an explicit finite 60-second HTTP budget')
    return True


def _validate_timeout_proof(proof: dict[str, Any], process: dict[str, Any],
                            row_limit: int, seconds: int | None, expected_store: int) -> None:
    policy = proof.get('http_timeout')
    events = proof.get('http_timeout_events')
    if (not isinstance(policy, dict) or policy != process.get('http_timeout')
            or type(proof.get('query_limit')) is not int or proof['query_limit'] != row_limit
            or type(process.get('query_limit')) is not int or process['query_limit'] != row_limit
            or type(policy.get('original_seconds')) is not int or policy['original_seconds'] != 30
            or type(policy.get('seconds')) is not int or policy['seconds'] != seconds
            or type(policy.get('capture_count')) is not int or not 1 <= policy['capture_count'] <= 4
            or policy.get('applied') is not True or policy.get('before_count') is not True
            or type(policy.get('store_rva')) is not int or policy['store_rva'] != expected_store
            or not isinstance(policy.get('captures'), list)
            or len(policy['captures']) != policy['capture_count']
            or not isinstance(events, list) or len(events) != policy['capture_count']
            or events != process.get('http_timeout_events')):
        raise ValueError('Native HTTP budget evidence binding failed')
    for index, (capture, event) in enumerate(zip(policy['captures'], events, strict=True)):
        if (not isinstance(capture, dict) or capture.get('original_seconds') != 30
                or capture.get('seconds') != seconds or capture.get('capture_count') != 1
                or type(capture.get('capture_count')) is not int or capture.get('applied') is not True
                or not isinstance(event, dict) or event.get('budget_state') != 'original'
                or event.get('different_client') is not (index > 0)):
            raise ValueError('Native HTTP budget per-client receipt failed')
