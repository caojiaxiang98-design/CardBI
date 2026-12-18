"""Review regressions for endpoint proof and safe complete tracebacks."""

from dataclasses import replace
import ssl
import traceback
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError

from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.readiness import MySqlP0ReadinessProbe, P0ReadinessProbeError
from cardbi.p0.readiness_inventory import READINESS_BODY_SHA256
from tests.unit.p0.test_readiness import _approved, _snapshot


@pytest.mark.parametrize("stage", ["database", "disk", "projection"])
def test_probe_full_traceback_suppresses_sensitive_causes(stage, monkeypatch):
    engine = create_engine("mysql+pymysql" + "://test@127.0.0.1:3307/cardbi_test")
    connection = MagicMock()
    connection.execution_options.return_value.__enter__.return_value = connection
    connection.exec_driver_sql.side_effect = DBAPIError(
        "SQL_SECRET_MARKER", {}, Exception("DSN_SECRET_MARKER")
    )
    monkeypatch.setattr(engine, "connect", lambda: connection)

    def disk():
        if stage == "disk":
            raise OSError("PATH_SECRET_MARKER")
        return 10

    if stage == "projection":
        connection.exec_driver_sql.side_effect = None
        connection.exec_driver_sql.return_value.one.return_value = ("user", "schema")
        connection.exec_driver_sql.return_value.all.return_value = [("grant",)]
        connection.exec_driver_sql.return_value.mappings.return_value.all.return_value = [
            dict.fromkeys(MySqlP0ReadinessProbe._FIELDS)
        ]
        connection.exec_driver_sql.side_effect = lambda sql, *args: (
            _definition_result()
            if sql == "CALL inspect_p0_readiness_definition()"
            else connection.exec_driver_sql.return_value
        )
    probe = MySqlP0ReadinessProbe(
        engine=engine, expected_grants=(), tls_identity="approved.host", available_disk_bytes=disk
    )
    if stage == "projection":

        def invalid_projection(*args, **kwargs):
            raise ValueError("SQL_SECRET_MARKER")

        monkeypatch.setattr(MySqlP0ReadinessProbe, "_snapshot_from_row", invalid_projection)
    with pytest.raises(P0ReadinessProbeError) as error:
        probe.inspect_readiness(build_round3_manifest())
    formatted = "".join(traceback.format_exception(error.value))
    assert all(
        marker not in formatted
        for marker in ("DSN_SECRET_MARKER", "PATH_SECRET_MARKER", "SQL_SECRET_MARKER")
    )
    assert error.value.__suppress_context__


@pytest.mark.parametrize(
    "host,drift,expected",
    [
        ("approved.host", None, "approved.host"),
        ("wrong.host", None, "tls.unavailable"),
        ("approved.host", "context", "tls.unavailable"),
        ("approved.host", "port", "tls.unavailable"),
        ("approved.host", "database", "tls.unavailable"),
        ("approved.host", "ca", "tls.unavailable"),
        ("approved.host", "socket_context", "tls.unavailable"),
        ("approved.host", "server_hostname", "tls.unavailable"),
    ],
)
def test_tls_identity_is_derived_from_verified_engine_endpoint(host, drift, expected, monkeypatch):
    engine = create_engine(
        "mysql+pymysql" + f"://test@{host}:3307/cardbi_test?ssl_ca=ca.pem&ssl_check_hostname=true"
    )
    connection = MagicMock()
    connection.execution_options.return_value.__enter__.return_value = connection
    connection.exec_driver_sql.return_value.one.return_value = ("user", "cipher")
    connection.exec_driver_sql.return_value.all.return_value = []
    connection.exec_driver_sql.return_value.mappings.return_value.all.return_value = [
        dict.fromkeys(MySqlP0ReadinessProbe._FIELDS)
    ]
    monkeypatch.setattr(engine, "connect", lambda: connection)
    observed = []
    probe = MySqlP0ReadinessProbe(
        engine=engine,
        expected_grants=(),
        tls_identity="approved.host",
        available_disk_bytes=lambda: 10,
    )
    args, params = engine.dialect.create_connect_args(engine.url)
    if drift == "ca":
        params["ssl"]["ca"] = "other-ca.pem"
    record = SimpleNamespace(info={})
    engine.dialect.dispatch.do_connect(engine.dialect, record, args, params)
    connection.info = record.info
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if drift == "context":
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    connection.connection.driver_connection = SimpleNamespace(
        host=host,
        port=3308 if drift == "port" else 3307,
        db="wrong_database" if drift == "database" else "cardbi_test",
        ctx=context,
        _sock=SimpleNamespace(
            context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            if drift == "socket_context"
            else context,
            server_hostname="wrong.host" if drift == "server_hostname" else host,
        ),
    )
    connection.exec_driver_sql.side_effect = lambda sql, *args: (
        _definition_result()
        if sql == "CALL inspect_p0_readiness_definition()"
        else connection.exec_driver_sql.return_value
    )

    def project(self, row, **kwargs):
        observed.append(kwargs["tls_identity"])
        return _snapshot(build_round3_manifest())

    monkeypatch.setattr(MySqlP0ReadinessProbe, "_snapshot_from_row", project)
    probe.inspect_readiness(build_round3_manifest())
    assert observed == [expected]


def _definition_result(digest=READINESS_BODY_SHA256, exact=1):
    result = MagicMock()
    result.mappings.return_value.all.return_value = [
        {"readiness_body_sha256": digest, "definition_metadata_exact": exact}
    ]
    return result


@pytest.mark.parametrize(
    "overrides",
    [
        {"ssl_verify_cert": False},
        {"ssl_verify_identity": False},
        {"ssl_verify_cert": False, "ssl_verify_identity": False},
        {"ssl_ca": "ca.pem", "ssl_verify_cert": True, "ssl_verify_identity": False},
        {"ssl_ca": "ca.pem", "ssl_verify_cert": False, "ssl_verify_identity": False},
        {"ssl_disabled": True},
    ],
)
def test_tls_effective_pymysql_overrides_fail_closed(overrides, monkeypatch):
    import pymysql

    # Construct the pinned driver's real context without opening a socket or
    # requiring a CA file. Keep driver option precedence, substitute only CA IO.
    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", lambda *args, **kwargs: None)
    engine = create_engine(
        "mysql+pymysql"
        + "://test@approved.host:3307/cardbi_test?ssl_ca=ca.pem&ssl_check_hostname=true"
    )
    connection = MagicMock()
    connection.execution_options.return_value.__enter__.return_value = connection
    connection.exec_driver_sql.return_value.one.return_value = ("user", "cipher")
    connection.exec_driver_sql.return_value.all.return_value = []
    connection.exec_driver_sql.return_value.mappings.return_value.all.return_value = [
        dict.fromkeys(MySqlP0ReadinessProbe._FIELDS)
    ]
    connection.exec_driver_sql.side_effect = lambda sql, *args: (
        _definition_result()
        if sql == "CALL inspect_p0_readiness_definition()"
        else connection.exec_driver_sql.return_value
    )
    monkeypatch.setattr(engine, "connect", lambda: connection)
    probe = MySqlP0ReadinessProbe(
        engine=engine,
        expected_grants=(),
        tls_identity="approved.host",
        available_disk_bytes=lambda: 10,
    )
    args, params = engine.dialect.create_connect_args(engine.url)
    params.update(overrides)
    record = SimpleNamespace(info={})
    engine.dialect.dispatch.do_connect(engine.dialect, record, args, params)
    driver = pymysql.Connection(*args, **params, defer_connect=True)
    context = getattr(driver, "ctx", None)
    driver._sock = SimpleNamespace(context=context, server_hostname="approved.host")
    connection.info = record.info
    connection.connection.driver_connection = driver
    observed = []

    def project(self, row, **kwargs):
        observed.append(kwargs["tls_identity"])
        return _snapshot(build_round3_manifest())

    monkeypatch.setattr(MySqlP0ReadinessProbe, "_snapshot_from_row", project)
    try:
        snapshot = probe.inspect_readiness(build_round3_manifest())
        assert observed == ["tls.unavailable"]
        assert snapshot.database_endpoint_sha256 == "0" * 64
    finally:
        driver._sock = None


@pytest.mark.parametrize(
    "digest,exact",
    [
        (READINESS_BODY_SHA256, 1),
        ("0" * 64, 1),
        (READINESS_BODY_SHA256, 0),
        (None, 0),
    ],
)
def test_independent_definition_attestation_controls_schema_exact(digest, exact, monkeypatch):
    engine = create_engine("mysql+pymysql" + "://test@127.0.0.1:3307/cardbi_test")
    connection = MagicMock()
    connection.execution_options.return_value.__enter__.return_value = connection
    connection.info = {}
    connection.exec_driver_sql.return_value.one.return_value = ("user", "cipher")
    connection.exec_driver_sql.return_value.all.return_value = []
    connection.exec_driver_sql.return_value.mappings.return_value.all.return_value = [
        dict.fromkeys(MySqlP0ReadinessProbe._FIELDS)
    ]
    connection.exec_driver_sql.side_effect = lambda sql, *args: (
        _definition_result(digest, exact)
        if sql == "CALL inspect_p0_readiness_definition()"
        else connection.exec_driver_sql.return_value
    )
    monkeypatch.setattr(engine, "connect", lambda: connection)
    probe = MySqlP0ReadinessProbe(
        engine=engine,
        expected_grants=(),
        tls_identity="approved.host",
        available_disk_bytes=lambda: 10,
    )
    monkeypatch.setattr(
        MySqlP0ReadinessProbe,
        "_snapshot_from_row",
        lambda self, row, **kwargs: _snapshot(build_round3_manifest()),
    )
    snapshot = probe.inspect_readiness(build_round3_manifest())
    assert snapshot.schema_exact is (digest == READINESS_BODY_SHA256 and exact == 1)
    if digest != READINESS_BODY_SHA256 or exact != 1:
        connection.exec_driver_sql.side_effect = lambda sql, *args: (
            _definition_result()
            if sql == "CALL inspect_p0_readiness_definition()"
            else connection.exec_driver_sql.return_value
        )
        clean = probe.inspect_readiness(build_round3_manifest())
        assert clean.schema_exact is True
        assert snapshot.schema_fingerprint_sha256 != clean.schema_fingerprint_sha256


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"unexpected": "value"}],
        [{"readiness_body_sha256": "invalid", "definition_metadata_exact": 1}],
        [{"readiness_body_sha256": READINESS_BODY_SHA256, "definition_metadata_exact": 2}],
    ],
)
def test_invalid_independent_definition_evidence_is_rejected(rows, monkeypatch):
    engine = create_engine("mysql+pymysql" + "://test@127.0.0.1:3307/cardbi_test")
    connection = MagicMock()
    connection.execution_options.return_value.__enter__.return_value = connection
    connection.info = {}
    connection.exec_driver_sql.return_value.one.return_value = ("user", "cipher")
    connection.exec_driver_sql.return_value.all.return_value = []
    definition = _definition_result()
    definition.mappings.return_value.all.return_value = rows
    connection.exec_driver_sql.side_effect = lambda sql, *args: (
        definition
        if sql == "CALL inspect_p0_readiness_definition()"
        else connection.exec_driver_sql.return_value
    )
    monkeypatch.setattr(engine, "connect", lambda: connection)
    probe = MySqlP0ReadinessProbe(
        engine=engine,
        expected_grants=(),
        tls_identity="approved.host",
        available_disk_bytes=lambda: 10,
    )
    with pytest.raises(P0ReadinessProbeError):
        probe.inspect_readiness(build_round3_manifest())


@pytest.mark.parametrize("continued", [False, True])
def test_renewed_readiness_accepts_exact_committed_predecessor(continued):
    manifest = build_round3_manifest()
    service, probe = _approved(manifest)
    # The production projection must prove this flag from exact attached chains.
    probe.snapshot = replace(
        probe.snapshot,
        formal_launch_consumed_count=1,
        complete_count=0 if continued else 1,
        halted_count=1 if continued else 0,
        census=replace(
            probe.snapshot.census,
            source_attempts=1,
            contained_child_launches=1,
            packages=0 if continued else 1,
            input_versions=0 if continued else 1,
            execution_intents=1,
        ),
        renewed_evidence_exact=True,
        authorized_ordinal=2,
    )
    candidate = service.check(manifest, renewed=True)
    probe.snapshot = replace(
        probe.snapshot,
        latest_approval=replace(
            probe.snapshot.latest_approval, readiness_sha256=candidate.readiness_sha256
        ),
    )
    assert service.check(manifest, renewed=True).ready
    assert not service.check(manifest).ready


def test_renewed_readiness_does_not_reapprove_an_unattempted_intent():
    manifest = build_round3_manifest()
    service, probe = _approved(manifest)
    approved = service.check(manifest).readiness_sha256
    probe.snapshot = replace(
        probe.snapshot,
        renewed_evidence_exact=True,
        recoverable_intent_count=1,
        authorized_ordinal=1,
        census=replace(probe.snapshot.census, execution_intents=1),
    )
    report = service.check(manifest, renewed=True)
    assert report.ready and report.readiness_sha256 == approved
    assert not service.check(manifest).ready
