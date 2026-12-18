"""Fail-closed identity adapters for a trusted local reverse proxy."""

from collections.abc import Callable
from datetime import datetime, timezone
import hashlib
import hmac

from fastapi import Request

from cardbi.contracts.access import ApplicationRole, Principal


IdentityResolver = Callable[[Request], Principal | None]


class HmacHeaderIdentityResolver:
    """Authenticate normalized identity headers signed by the local TLS proxy."""

    def __init__(self, secret: bytes, *, maximum_age_seconds: int) -> None:
        if not isinstance(secret, bytes) or len(secret) < 32:
            raise ValueError("identity signing secret is invalid")
        if type(maximum_age_seconds) is not int or not 1 <= maximum_age_seconds <= 300:
            raise ValueError("identity maximum age is invalid")
        self._secret = secret
        self._maximum_age = maximum_age_seconds

    def __call__(self, request: Request) -> Principal | None:
        actor = request.headers.get("x-cardbi-actor", "")
        role_text = request.headers.get("x-cardbi-role", "")
        institutions_text = request.headers.get("x-cardbi-institutions", "")
        timestamp_text = request.headers.get("x-cardbi-timestamp", "")
        signature = request.headers.get("x-cardbi-signature", "")
        if not all((actor, role_text, institutions_text, timestamp_text, signature)):
            return None
        try:
            timestamp = int(timestamp_text)
            now = int(datetime.now(timezone.utc).timestamp())
            if abs(now - timestamp) > self._maximum_age:
                return None
            role = ApplicationRole(role_text)
            institutions = tuple(item for item in institutions_text.split(",") if item)
            principal = Principal(actor, role, institutions)
        except TypeError, ValueError:
            return None
        canonical = "\n".join(
            (
                timestamp_text,
                actor,
                role.value,
                ",".join(principal.institution_ids),
                request.method.upper(),
                request.url.path,
            )
        ).encode("utf-8")
        expected = hmac.new(self._secret, canonical, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature.lower()):
            return None
        return principal


__all__ = ["HmacHeaderIdentityResolver", "IdentityResolver"]
