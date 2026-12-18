"""Pure authentication boundary tests; no server or external resources."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from cardbi.contracts.access import ApplicationRole
from cardbi.local_validation import security


HEADERS = (
    ("host", "127.0.0.1:8091"),
    ("origin", "http://127.0.0.1:8091"),
    ("sec-fetch-site", "same-origin"),
)

NAVIGATION_HEADERS = (
    ("host", "127.0.0.1:8091"),
    ("sec-fetch-site", "none"),
    ("sec-fetch-mode", "navigate"),
    ("sec-fetch-dest", "document"),
)


class Clock:
    now = datetime(2026, 10, 19, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def setup_auth():
    clock = Clock()
    auth = security.LocalSessionAuthenticator(
        actor_ref="local-operator",
        institution_ids=("001",),
        allowed_institution_ids=("001", "002"),
        clock=clock,
    )
    return auth, clock


def login(auth):
    return auth.exchange_bootstrap(auth.take_bootstrap_for_terminal(), headers=HEADERS)


def test_bootstrap_single_use_and_safe_results():
    auth, _ = setup_auth()
    code = auth.take_bootstrap_for_terminal()
    with pytest.raises(security.LocalSecurityError):
        auth.take_bootstrap_for_terminal()
    with pytest.raises(security.LocalSecurityError):
        auth.exchange_bootstrap("wrong", headers=HEADERS)
    grant = auth.exchange_bootstrap(code, headers=HEADERS)
    assert grant.cookie.value != grant.csrf_token
    assert grant.cookie.httponly and grant.cookie.samesite == "strict"
    assert not grant.cookie.secure and grant.cookie.path == "/"
    assert grant.principal.role is ApplicationRole.ADMINISTRATOR
    assert grant.principal.institution_ids == ("001",)
    for value in (auth, grant, grant.cookie, grant.principal):
        assert all(
            secret not in repr(value) for secret in (code, grant.cookie.value, grant.csrf_token)
        )
    with pytest.raises(security.LocalSecurityError):
        auth.exchange_bootstrap(code, headers=HEADERS)


def test_bootstrap_race_has_one_winner():
    auth, _ = setup_auth()
    code = auth.take_bootstrap_for_terminal()

    def exchange(_):
        try:
            auth.exchange_bootstrap(code, headers=HEADERS)
            return True
        except security.LocalSecurityError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(exchange, range(16))) == 1


@pytest.mark.parametrize(
    "cookie,csrf",
    [(None, None), ("forged", None), ("valid", "forged"), ("valid", "x" * 10000), ("valid", "é")],
)
def test_forged_credentials_fail_safely(cookie, csrf):
    auth, _ = setup_auth()
    grant = login(auth)
    with pytest.raises(security.LocalSecurityError) as caught:
        auth.authenticate(
            grant.cookie.value if cookie == "valid" else cookie,
            method="POST",
            headers=HEADERS,
            csrf_token=csrf,
        )
    assert str(caught.value) in {"AUTHENTICATION_REQUIRED", "REQUEST_REJECTED"}
    assert "forged" not in repr(caught.value)


@pytest.mark.parametrize("elapsed", [timedelta(minutes=30), timedelta(hours=8)])
def test_expiry_boundaries_and_removal(elapsed):
    auth, clock = setup_auth()
    grant = login(auth)
    if elapsed == timedelta(hours=8):
        for _ in range(16):
            clock.now += timedelta(minutes=29)
            auth.authenticate(grant.cookie.value, method="GET", headers=HEADERS)
        clock.now = datetime(2026, 10, 19, 8, tzinfo=UTC)
    else:
        clock.now += elapsed
    with pytest.raises(security.LocalSecurityError):
        auth.authenticate(grant.cookie.value, method="GET", headers=HEADERS)
    clock.now = datetime(2026, 10, 19, tzinfo=UTC)
    with pytest.raises(security.LocalSecurityError):
        auth.authenticate(grant.cookie.value, method="GET", headers=HEADERS)


def test_valid_write_logout_restart_and_idle_refresh():
    auth, clock = setup_auth()
    grant = login(auth)
    clock.now += timedelta(minutes=29)
    assert (
        auth.authenticate(
            grant.cookie.value, method="POST", headers=HEADERS, csrf_token=grant.csrf_token
        )
        == grant.principal
    )
    clock.now += timedelta(minutes=29)
    auth.authenticate(grant.cookie.value, method="GET", headers=HEADERS)
    other, _ = setup_auth()
    with pytest.raises(security.LocalSecurityError):
        other.authenticate(grant.cookie.value, method="GET", headers=HEADERS)
    auth.logout(grant.cookie.value, headers=HEADERS, csrf_token=grant.csrf_token)
    with pytest.raises(security.LocalSecurityError):
        auth.authenticate(grant.cookie.value, method="GET", headers=HEADERS)


@pytest.mark.parametrize(
    "headers",
    [
        (),
        (("host", "localhost:8091"),),
        (("host", "127.0.0.1:8091,evil"),),
        HEADERS + (("Host", "127.0.0.1:8091"),),
        HEADERS + (("forwarded", "host=evil"),),
        HEADERS + (("x-forwarded-host", "evil"),),
        HEADERS + (("x-forwarded-for", "127.0.0.1"),),
        (HEADERS[0], ("origin", "http://evil"), HEADERS[2]),
        (HEADERS[0], HEADERS[1], ("sec-fetch-site", "cross-site")),
        HEADERS[:2],
        (HEADERS[0], HEADERS[2]),
    ],
)
def test_login_guard_rejects_unsafe_headers_without_consuming_code(headers):
    auth, _ = setup_auth()
    code = auth.take_bootstrap_for_terminal()
    with pytest.raises(security.LocalSecurityError):
        auth.exchange_bootstrap(code, headers=headers)
    auth.exchange_bootstrap(code, headers=HEADERS)


def test_guard_methods_missing_metadata_and_trusted_nonbrowser():
    auth, _ = setup_auth()
    grant = login(auth)
    host = HEADERS[:1]
    auth.authenticate(grant.cookie.value, method="GET", headers=host)
    for method in ("TRACE", "CONNECT", "post", "POST"):
        with pytest.raises(security.LocalSecurityError):
            auth.authenticate(
                grant.cookie.value, method=method, headers=host, csrf_token=grant.csrf_token
            )
    auth.authenticate(
        grant.cookie.value,
        method="POST",
        headers=HEADERS[:2],
        csrf_token=grant.csrf_token,
        trusted_nonbrowser=True,
    )


def test_scope_configuration_and_bounded_bootstrap_attempts():
    with pytest.raises(security.LocalSecurityError):
        security.LocalSessionAuthenticator(
            actor_ref="actor", institution_ids=("003",), allowed_institution_ids=("001",)
        )
    auth, _ = setup_auth()
    code = auth.take_bootstrap_for_terminal()
    for _ in range(5):
        with pytest.raises(security.LocalSecurityError):
            auth.exchange_bootstrap("x" * 10000, headers=HEADERS)
    with pytest.raises(security.LocalSecurityError):
        auth.exchange_bootstrap(code, headers=HEADERS)


def test_failed_write_does_not_refresh_idle():
    auth, clock = setup_auth()
    grant = login(auth)
    clock.now += timedelta(minutes=29)
    with pytest.raises(security.LocalSecurityError):
        auth.authenticate(grant.cookie.value, method="POST", headers=HEADERS, csrf_token="bad")
    clock.now += timedelta(minutes=1)
    with pytest.raises(security.LocalSecurityError):
        auth.authenticate(grant.cookie.value, method="GET", headers=HEADERS)


def test_throttle_recovers_without_consuming_bootstrap():
    auth, clock = setup_auth()
    code = auth.take_bootstrap_for_terminal()
    for _ in range(5):
        with pytest.raises(security.LocalSecurityError):
            auth.exchange_bootstrap("wrong", headers=HEADERS)
    with pytest.raises(security.LocalSecurityError):
        auth.exchange_bootstrap(code, headers=HEADERS)
    clock.now += timedelta(minutes=1)
    auth.exchange_bootstrap(code, headers=HEADERS)


@pytest.mark.parametrize(
    "extra",
    [
        (("host", "127.0.0.1:8091"),),
        (("origin", "http://evil"),),
        (("x-forwarded-proto", "http"),),
        (("sec-fetch-site", "cross-site"),),
    ],
)
def test_authenticated_read_write_and_logout_reject_bad_headers(extra):
    auth, _ = setup_auth()
    grant = login(auth)
    for method in ("GET", "POST"):
        with pytest.raises(security.LocalSecurityError):
            auth.authenticate(
                grant.cookie.value,
                method=method,
                headers=HEADERS + extra,
                csrf_token=grant.csrf_token,
            )
    with pytest.raises(security.LocalSecurityError):
        auth.logout(grant.cookie.value, headers=HEADERS + extra, csrf_token=grant.csrf_token)
    auth.authenticate(grant.cookie.value, method="GET", headers=HEADERS)


def test_injected_token_source_and_clock_run_outside_state_lock():
    values = iter(("b" * 43, "c" * 43, "d" * 43))
    auth = None

    def clock():
        # Reentrant terminal access must fail safely, not deadlock on the state lock.
        with pytest.raises(security.LocalSecurityError):
            auth.take_bootstrap_for_terminal()
        return datetime(2026, 10, 19, tzinfo=UTC)

    def tokens():
        if auth is not None:
            with pytest.raises(security.LocalSecurityError):
                auth.take_bootstrap_for_terminal()
        return next(values)

    auth = security.LocalSessionAuthenticator(
        actor_ref="operator",
        institution_ids=("001",),
        allowed_institution_ids=("001",),
        clock=clock,
        token_factory=tokens,
    )
    grant = login(auth)
    assert grant.cookie.value == "c" * 43
    assert grant.csrf_token == "d" * 43
    auth.authenticate(grant.cookie.value, method="GET", headers=HEADERS)


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_deliberate_navigation_admitted_without_granting_identity(method):
    security.guard_request(method=method, headers=NAVIGATION_HEADERS)
    auth, _ = setup_auth()
    with pytest.raises(security.LocalSecurityError) as caught:
        auth.authenticate(None, method=method, headers=NAVIGATION_HEADERS)
    assert caught.value.code is security.SecurityCode.AUTHENTICATION_REQUIRED
    grant = login(auth)
    assert (
        auth.authenticate(grant.cookie.value, method=method, headers=NAVIGATION_HEADERS)
        == grant.principal
    )


@pytest.mark.parametrize(
    "replacement",
    [
        ("host", "localhost:8091"),
        ("host", "127.0.0.1:8091,evil"),
        ("sec-fetch-site", "cross-site"),
        ("sec-fetch-site", "same-site"),
        ("sec-fetch-mode", "cors"),
        ("sec-fetch-mode", ""),
        ("sec-fetch-dest", "iframe"),
        ("sec-fetch-dest", ""),
    ],
)
def test_navigation_rejects_inexact_host_or_metadata(replacement):
    headers = tuple(
        replacement if name == replacement[0] else (name, value)
        for name, value in NAVIGATION_HEADERS
    )
    with pytest.raises(security.LocalSecurityError):
        security.guard_request(method="GET", headers=headers)


@pytest.mark.parametrize("missing", ["sec-fetch-mode", "sec-fetch-dest"])
def test_navigation_requires_both_mode_and_destination(missing):
    headers = tuple(pair for pair in NAVIGATION_HEADERS if pair[0] != missing)
    with pytest.raises(security.LocalSecurityError):
        security.guard_request(method="GET", headers=headers)


@pytest.mark.parametrize("method", ["OPTIONS", "POST", "PUT", "PATCH", "DELETE"])
def test_navigation_metadata_never_exempts_other_methods(method):
    with pytest.raises(security.LocalSecurityError):
        security.guard_request(
            method=method, headers=NAVIGATION_HEADERS + HEADERS[1:2], trusted_nonbrowser=True
        )


@pytest.mark.parametrize(
    "name,value",
    [
        ("Host", "127.0.0.1:8091"),
        ("Sec-Fetch-Site", "none"),
        ("Sec-Fetch-Mode", "navigate"),
        ("Sec-Fetch-Dest", "document"),
    ],
)
def test_duplicate_navigation_security_headers_rejected(name, value):
    with pytest.raises(security.LocalSecurityError):
        security.guard_request(method="GET", headers=NAVIGATION_HEADERS + ((name, value),))


@pytest.mark.parametrize(
    "name,value",
    [
        ("origin", "http://evil"),
        ("forwarded", "host=evil"),
        ("x-forwarded-host", "127.0.0.1:8091"),
    ],
)
def test_navigation_does_not_bypass_origin_or_forwarded_rejection(name, value):
    with pytest.raises(security.LocalSecurityError):
        security.guard_request(method="GET", headers=NAVIGATION_HEADERS + ((name, value),))


@pytest.mark.parametrize(
    "name,value",
    [
        ("Sec-Fetch-Mode", "cors"),
        ("Sec-Fetch-Dest", "empty"),
    ],
)
def test_same_origin_writes_reject_duplicate_new_security_headers(name, value):
    headers = HEADERS + ((name.lower(), value), (name, value))
    with pytest.raises(security.LocalSecurityError):
        security.guard_request(method="POST", headers=headers)


def test_navigation_cannot_exchange_bootstrap_or_bypass_csrf():
    auth, _ = setup_auth()
    code = auth.take_bootstrap_for_terminal()
    with pytest.raises(security.LocalSecurityError):
        auth.exchange_bootstrap(code, headers=NAVIGATION_HEADERS + HEADERS[1:2])
    grant = auth.exchange_bootstrap(code, headers=HEADERS)
    with pytest.raises(security.LocalSecurityError):
        auth.authenticate(
            grant.cookie.value,
            method="POST",
            headers=NAVIGATION_HEADERS + HEADERS[1:2],
            csrf_token=grant.csrf_token,
        )
    with pytest.raises(security.LocalSecurityError):
        auth.authenticate(grant.cookie.value, method="POST", headers=HEADERS)
