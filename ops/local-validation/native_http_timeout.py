"""Narrow local compatibility adapter for a child CLI's 30-to-60 second budget.

Only synthetic capability/context checks live here. The driver owns process identity,
debug-event ordering and aggregate receipts; no executable or process is opened here.
"""

import re
import struct
from typing import Any


_CONSTRUCTOR = "smartbiaic/internal/transport.New"
_MAGIC = bytes.fromhex("f1 ff ff ff 00 00 01 08")
_DEFAULT = bytes.fromhex("48 ba 00 ac 23 fc 06 00 00 00")
_STORE = bytes.fromhex("48 8b 4c 24 28 48 89 48 28")
_TAIL = bytes.fromhex("48 89 42 30")


def _unique(code: bytes, pattern: bytes) -> int:
    position = code.find(pattern)
    if position < 0 or code.find(pattern, position + 1) >= 0:
        raise ValueError("Unknown or ambiguous HTTP timeout instruction layout")
    return position


def locate_http_timeout_store(image_bytes: bytes) -> int:
    """Return the validated http.Client.Timeout store RVA, never a fixed address."""
    # Import lazily: loading this helper must not initialize a native debugger.
    from native_query_count import _Image, _go_functions

    image = _Image(image_bytes)
    headers = []
    position = 0
    while (position := image_bytes.find(_MAGIC, position)) >= 0:
        try:
            _go_functions(image, position)
        except ValueError, UnicodeError:
            pass
        else:
            headers.append(position)
        position += len(_MAGIC)
    if len(headers) != 1:
        raise ValueError("Unknown or ambiguous Go pclntab layout")

    header = headers[0]
    nfunc, _, _, names, _, _, _, pcln = image.unpack("<8Q", header + 8)
    text_rva = next(rva for rva, _, _, name in image.sections if name == b".text")
    table = header + pcln
    constructors = []
    # The shared parser validates boundaries but intentionally only returns count
    # symbols. Resolve this additional symbol without changing its global filters.
    for index in range(nfunc):
        entry, meta = image.unpack("<II", table + index * 8)
        end = image.unpack("<I", table + (index + 1) * 8)[0]
        _, name_offset = image.unpack("<Ii", table + meta)
        start = header + names + name_offset
        terminator = image_bytes.find(b"\0", start, min(start + 4096, len(image_bytes)))
        name = image.read(start, terminator - start).decode("utf-8", errors="strict")
        if name == _CONSTRUCTOR:
            rva = text_rva + entry
            constructors.append((rva, image.read(image.offset(rva, end - entry), end - entry)))
    if len(constructors) != 1:
        raise ValueError("Missing or ambiguous transport.New constructor")
    rva, code = constructors[0]
    default = _unique(code, _DEFAULT)
    store = _unique(code, _STORE)
    tail = _unique(code, _TAIL)
    # TEST RCX,RCX selects the DX default via CMOVE DX->RCX. The selected
    # value must be saved in precisely the stack slot later loaded for the store.
    # Accept the two equivalent placements of MOV (which leaves flags intact).
    test = bytes.fromhex("48 85 c9")
    select = bytes.fromhex("48 0f 44 ca 48 89 4c 24 28")
    selections = list(
        re.finditer(
            b"(?:"
            + re.escape(test + _DEFAULT)
            + b"|"
            + re.escape(_DEFAULT + test)
            + b")"
            + re.escape(select),
            code,
        )
    )
    if (
        len(selections) != 1
        or not selections[0].start() <= default < selections[0].end() <= store < tail
    ):
        raise ValueError("Unsupported HTTP timeout default selection or constructor tail")
    return rva + store + 5


def _validate_target(target: int) -> None:
    if type(target) is not int or not 0 < target < 2**64:
        raise ValueError("Invalid HTTP timeout target")


def arm_http_timeout(windows: Any, handle: int, target: int) -> None:
    """Arm DR1 for execution, retaining DR0 and the rest of the thread context."""
    _validate_target(target)
    holder, address, value = windows.context(handle, 0x100013)
    dr1 = struct.unpack_from("<Q", value, 80)[0]
    dr7 = struct.unpack_from("<Q", value, 112)[0]
    if dr1 or dr7 & (3 << 2):
        raise ValueError("HTTP timeout debug register DR1 is occupied")
    struct.pack_into("<Q", value, 80, target)
    struct.pack_into("<Q", value, 112, (dr7 & ~(15 << 20)) | (1 << 2))
    if not windows.kernel.SetThreadContext(handle, address):
        raise OSError("Could not arm HTTP timeout context")
    # Keep the aligned allocation owner alive through SetThreadContext.
    del holder


def apply_http_timeout(
    windows: Any, handle: int, target: int, seconds: int
) -> dict[str, int | bool]:
    """At the validated store only, replace RCX=30e9 with the finite RCX=60e9."""
    if type(seconds) is not int or seconds != 60:
        raise ValueError("HTTP timeout policy requires exactly 60 integer seconds")
    _validate_target(target)
    holder, address, value = windows.context(handle, 0x100013)
    if (
        struct.unpack_from("<Q", value, 248)[0] != target
        or struct.unpack_from("<Q", value, 120)[0] == 0
        or struct.unpack_from("<Q", value, 128)[0] != 30_000_000_000
    ):
        raise ValueError("HTTP timeout store context does not match the policy")
    flags = struct.unpack_from("<I", value, 68)[0]
    struct.pack_into("<Q", value, 128, 60_000_000_000)
    # Leave DR1/DR7 armed: a later constructor must remain observable so the
    # driver can reject multiple captures. RF resumes this instruction once.
    struct.pack_into("<Q", value, 104, 0)
    struct.pack_into("<I", value, 68, flags | (1 << 16))
    if not windows.kernel.SetThreadContext(handle, address):
        raise OSError("Could not apply HTTP timeout context")
    del holder
    return {"original_seconds": 30, "seconds": 60, "capture_count": 1, "applied": True}
