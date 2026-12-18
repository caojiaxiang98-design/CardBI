"""Authenticated option continuation bound to one actor and frozen query."""

import base64
from hashlib import sha256
import hmac
import json
from typing import cast

from cardbi.contracts.report_input import SafeCode, _canonical, _reject
from cardbi.local_validation.contracts import LocalMerchantKey
from .query_contracts import OptionKey

MAX_CURSOR_CHARS = 2048
# The service prepends the 64-character dataset SHA256 and '~'.
MAX_INNER_CURSOR_CHARS = MAX_CURSOR_CHARS - 65


def _context_digest(context: tuple[str, ...]) -> str:
    return sha256(_canonical(context)).hexdigest()


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value: str) -> bytes:
    raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if _encode(raw) != value:
        _reject(SafeCode.INVALID_ID)
    return raw


class OptionCursor:
    def __init__(self, key: bytes) -> None:
        if type(key) is not bytes or not 32 <= len(key) <= 128:
            _reject()
        self._key = key

    def seal(self, context: tuple[str, ...], position: OptionKey) -> str:
        value: str | list[str] = (
            [position.institution_id, position.merchant_id]
            if isinstance(position, LocalMerchantKey)
            else position
        )
        payload = _canonical(
            {"version": "v2", "context_sha256": _context_digest(context), "position": value}
        )
        token = _encode(payload) + "." + _encode(hmac.digest(self._key, payload, sha256))
        if len(token) > MAX_INNER_CURSOR_CHARS:
            _reject(SafeCode.LIMIT_EXCEEDED)
        return token

    def open(self, token: str, context: tuple[str, ...], *, merchant: bool) -> OptionKey:
        result: object = None
        valid = False
        try:
            if type(token) is not str or len(token) > MAX_INNER_CURSOR_CHARS:
                _reject()
            body, signature = token.split(".")
            payload = _decode(body)
            expected = hmac.digest(self._key, payload, sha256)
            if not hmac.compare_digest(_decode(signature), expected):
                _reject()
            item = json.loads(payload)
            if (
                type(item) is not dict
                or set(item) != {"version", "context_sha256", "position"}
                or item["version"] != "v2"
                or type(item["context_sha256"]) is not str
                or not hmac.compare_digest(item["context_sha256"], _context_digest(context))
            ):
                _reject()
            value = item["position"]
            if merchant:
                if (
                    type(value) is not list
                    or len(value) != 2
                    or any(type(v) is not str for v in value)
                ):
                    _reject()
                result = LocalMerchantKey(value[0], value[1])
            else:
                if type(value) is not str:
                    _reject()
                result = value
            valid = True
        except ValueError, UnicodeError, TypeError:
            pass
        if not valid:
            _reject(SafeCode.INVALID_ID)
        return cast(OptionKey, result)
