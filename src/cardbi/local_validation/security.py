"""Process-local loopback authentication; no persistence or transport side effects."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from secrets import compare_digest, token_urlsafe
from threading import Lock
from typing import Literal

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_input import SnapshotContractError

type Headers = Sequence[tuple[str, str]]


class SecurityCode(StrEnum):
    AUTHENTICATION_REQUIRED = "AUTHENTICATION_REQUIRED"
    REQUEST_REJECTED = "REQUEST_REJECTED"
    BOOTSTRAP_UNAVAILABLE = "BOOTSTRAP_UNAVAILABLE"
    INVALID_CONFIGURATION = "INVALID_CONFIGURATION"


class LocalSecurityError(Exception):
    """Closed codes only: never include request or credential material."""

    def __init__(self, code: SecurityCode) -> None:
        self.code = code if isinstance(code, SecurityCode) else SecurityCode.REQUEST_REJECTED
        super().__init__(self.code.value)


@dataclass(frozen=True, slots=True, repr=False)
class SessionCookie:
    value: str
    name: str = "cardbi_local_session"
    httponly: bool = True
    samesite: Literal["strict"] = "strict"
    secure: bool = False
    path: str = "/"
    # No Domain attribute: assembly must set a host-only cookie.


@dataclass(frozen=True, slots=True, repr=False)
class SessionGrant:
    """Explicit transport material; browser status must use principal alone."""

    principal: Principal
    cookie: SessionCookie
    csrf_token: str


@dataclass(slots=True, repr=False)
class _Session:
    csrf_token: str
    created: datetime
    accessed: datetime


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _token_valid(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 128
        and value.isascii()
        and all(c.isalnum() or c in "-_" for c in value)
    )


def guard_request(*, method: str, headers: Headers, trusted_nonbrowser: bool = False) -> None:
    """Receive raw header pairs, preserving duplicates; no proxy trust.

    GET/HEAD/OPTIONS permit absent Origin/Fetch Metadata. Writes require Origin
    and same-origin Fetch Metadata; only trusted assembly may allow missing
    Fetch Metadata. GET/HEAD also admit site=none only for navigate/document
    entry. This request guard never grants an authenticated identity.
    """
    if method not in {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"}:
        raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)
    values: dict[str, str] = {}
    if len(headers) > 100:
        raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)
    for name, value in headers:
        key = name.lower()
        if key == "forwarded" or key.startswith("x-forwarded-"):
            raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)
        if key in {"host", "origin", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest"}:
            if key in values:
                raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)
            values[key] = value
    write = method not in {"GET", "HEAD", "OPTIONS"}
    origin, site = values.get("origin"), values.get("sec-fetch-site")
    deliberate_navigation = (
        method in {"GET", "HEAD"}
        and site == "none"
        and values.get("sec-fetch-mode") == "navigate"
        and values.get("sec-fetch-dest") == "document"
    )
    if (
        values.get("host") != "127.0.0.1:8091"
        or (origin is not None and origin != "http://127.0.0.1:8091")
        or (site is not None and site != "same-origin" and not deliberate_navigation)
        or (write and origin is None)
        or (write and site is None and not trusted_nonbrowser)
    ):
        raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)


class LocalSessionAuthenticator:
    """One bootstrap, at most one session, five failed guesses per minute.

    Clock and token factory are trusted assembly dependencies, called outside
    the state lock. A process restart creates a fresh independent instance.
    """

    def __init__(
        self,
        *,
        actor_ref: str,
        institution_ids: tuple[str, ...],
        allowed_institution_ids: tuple[str, ...],
        clock: Callable[[], datetime] = _utc_now,
        token_factory: Callable[[], str] = token_urlsafe,
    ) -> None:
        try:
            allowed = Principal(actor_ref, ApplicationRole.ADMINISTRATOR, allowed_institution_ids)
            principal = Principal(actor_ref, ApplicationRole.ADMINISTRATOR, institution_ids)
        except SnapshotContractError, TypeError, ValueError:
            raise LocalSecurityError(SecurityCode.INVALID_CONFIGURATION) from None
        if not set(principal.institution_ids) <= set(allowed.institution_ids):
            raise LocalSecurityError(SecurityCode.INVALID_CONFIGURATION)
        self._principal = principal
        self._clock = clock
        self._token_factory = token_factory
        self._lock = Lock()
        self._bootstrap: str | None = self._new_token()
        self._terminal_taken = False
        self._sessions: dict[str, _Session] = {}
        self._failures = 0
        self._failure_window: datetime | None = None
        self._last_clock: datetime | None = None

    def _new_token(self) -> str:
        value = self._token_factory()
        if not _token_valid(value) or len(value) < 32:
            raise LocalSecurityError(SecurityCode.INVALID_CONFIGURATION)
        return value

    def _now(self) -> datetime:
        value = self._clock()
        if (
            not isinstance(value, datetime)
            or value.tzinfo is None
            or value.utcoffset() != timedelta(0)
        ):
            raise LocalSecurityError(SecurityCode.INVALID_CONFIGURATION)
        return value

    def _advance(self, now: datetime) -> datetime:
        # Concurrent callbacks can arrive out of order; never move state time back.
        self._last_clock = max(now, self._last_clock) if self._last_clock else now
        return self._last_clock

    def take_bootstrap_for_terminal(self) -> str:
        """Return once to the terminal caller only; never use in a browser route."""
        with self._lock:
            if self._terminal_taken or self._bootstrap is None:
                raise LocalSecurityError(SecurityCode.BOOTSTRAP_UNAVAILABLE)
            self._terminal_taken = True
            return self._bootstrap

    def exchange_bootstrap(
        self, code: str, *, headers: Headers, trusted_nonbrowser: bool = False
    ) -> SessionGrant:
        guard_request(method="POST", headers=headers, trusted_nonbrowser=trusted_nonbrowser)
        now = self._now()
        # Fast bounded admission before generating any session material.
        with self._lock:
            now = self._advance(now)
            if self._bootstrap is None or not self._terminal_taken:
                raise LocalSecurityError(SecurityCode.BOOTSTRAP_UNAVAILABLE)
            if self._failure_window is None or now - self._failure_window >= timedelta(minutes=1):
                self._failure_window, self._failures = now, 0
            if self._failures >= 5:
                raise LocalSecurityError(SecurityCode.BOOTSTRAP_UNAVAILABLE)
            if not _token_valid(code) or not compare_digest(code, self._bootstrap):
                self._failures += 1
                raise LocalSecurityError(SecurityCode.AUTHENTICATION_REQUIRED)
        cookie, csrf = self._new_token(), self._new_token()
        if cookie == csrf or cookie == code or csrf == code:
            raise LocalSecurityError(SecurityCode.INVALID_CONFIGURATION)
        with self._lock:
            if self._bootstrap is None or not compare_digest(code, self._bootstrap):
                raise LocalSecurityError(SecurityCode.BOOTSTRAP_UNAVAILABLE)
            self._bootstrap = None
            now = self._advance(now)
            self._sessions[cookie] = _Session(csrf, now, now)
        return SessionGrant(self._principal, SessionCookie(cookie), csrf)

    def _authenticated(
        self, cookie: str | None, csrf_token: str | None, method: str, now: datetime
    ) -> _Session:
        if not _token_valid(cookie):
            raise LocalSecurityError(SecurityCode.AUTHENTICATION_REQUIRED)
        assert cookie is not None
        session = self._sessions.get(cookie)
        if session is None:
            raise LocalSecurityError(SecurityCode.AUTHENTICATION_REQUIRED)
        if now - session.accessed >= timedelta(minutes=30) or now - session.created >= timedelta(
            hours=8
        ):
            del self._sessions[cookie]
            raise LocalSecurityError(SecurityCode.AUTHENTICATION_REQUIRED)
        if method not in {"GET", "HEAD", "OPTIONS"} and (
            not isinstance(csrf_token, str)
            or not _token_valid(csrf_token)
            or not compare_digest(csrf_token, session.csrf_token)
        ):
            raise LocalSecurityError(SecurityCode.REQUEST_REJECTED)
        return session

    def authenticate(
        self,
        cookie: str | None,
        *,
        method: str,
        headers: Headers,
        csrf_token: str | None = None,
        trusted_nonbrowser: bool = False,
    ) -> Principal:
        guard_request(method=method, headers=headers, trusted_nonbrowser=trusted_nonbrowser)
        now = self._now()
        with self._lock:
            now = self._advance(now)
            session = self._authenticated(cookie, csrf_token, method, now)
            session.accessed = now
            return self._principal

    def logout(
        self,
        cookie: str | None,
        *,
        headers: Headers,
        csrf_token: str | None,
        trusted_nonbrowser: bool = False,
    ) -> None:
        guard_request(method="POST", headers=headers, trusted_nonbrowser=trusted_nonbrowser)
        now = self._now()
        with self._lock:
            self._authenticated(cookie, csrf_token, "POST", self._advance(now))
            assert cookie is not None
            del self._sessions[cookie]
