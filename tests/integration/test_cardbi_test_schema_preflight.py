"""Exercise deployment gates using session-local, synthetic cardbi_test metadata.

Only metadata query sources are redirected in an in-memory copy of the real shell
program. MySQL evaluates the original predicates, and sh controls deployment flow.
Temporary tables disappear with each connection; no shared schema, routine, grant,
or account is modified, even while other cardbi_test migration tests are running.
"""

from dataclasses import dataclass
from pathlib import Path
import re
import shlex
import subprocess

import pytest
from tests.unit.p0.readiness_inventory import authored_routine_bodies


pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[2]
_READING = {
    "assert_p0_downgrade_safe",
    "validate_p0_affected_chains",
    "validate_p0_current_authorization",
    "validate_p0_affected_chains_read_view",
    "validate_p0_current_authorization_read_view",
    "inspect_p0_continuation_decision",
    "inspect_p0_readiness",
    "inspect_p0_readiness_definition",
    "inspect_p0_campaign_status",
    "inspect_p0_campaign_report",
}
_MODIFYING = {
    "lock_p0_authorization_scope",
    "validate_p0_source_start",
    "reconcile_p0_registration_evidence",
    "reconcile_p0_runtime_source",
    "authorize_p0_dispatch",
    "evaluate_p0_execution_intent",
    "recover_p0_execution_intent",
    "record_smartbi_source_effect_resolution",
    "create_p0_execution_intent",
    "attach_p0_source_evidence",
    "attach_p0_input_evidence",
    "record_p0_managed_node_approval",
    "record_p0_continuation",
}
_FINAL_COLUMNS = (
    "source_resource_id",
    "institution_id",
    "business_date",
    "campaign_id",
    "ordinal",
)


def _migration_bodies() -> dict[str, str]:
    """Use emitted migration bodies as inputs; the shell pins identity independently."""
    bodies = authored_routine_bodies(revision="20261008_08")
    assert set(bodies) == _READING | _MODIFYING
    assert len(bodies) == 23
    return bodies


def _sql_text(value: str) -> str:
    # Static SQL bodies contain quotes. Hex literals avoid shell/SQL re-escaping.
    return "CONVERT(0x" + value.encode("utf-8").hex() + " USING utf8mb4)"


@dataclass(frozen=True)
class _PreflightMetadata:
    setup_sql: str
    routine_relation: str


def _literal_relation(columns: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    if not rows:
        return "SELECT " + ",".join(f"NULL AS {name}" for name in columns) + " WHERE FALSE"
    return "\nUNION ALL\n".join(
        "SELECT "
        + ",".join(
            f"{_sql_text(value)} AS {column}" for column, value in zip(columns, values, strict=True)
        )
        for values in rows
    )


def _routine_relation(
    bodies: dict[str, str],
    *,
    changed_routine: str = "",
    security_type: str = "DEFINER",
    definer: str = "cardbi_p0_definer@%",
    missing_routine: str = "",
    wrong_access: bool = False,
) -> str:
    rows = []
    for name, definition in sorted(bodies.items()):
        if name == missing_routine:
            continue
        access = (
            "READS SQL DATA"
            if name in _READING | {"inspect_p0_rebound_intent"}
            else "MODIFIES SQL DATA"
        )
        if wrong_access and name == changed_routine:
            access = "CONTAINS SQL"
        rows.append(
            (
                "cardbi_test",
                name,
                "PROCEDURE",
                security_type if name == changed_routine else "DEFINER",
                definer if name == changed_routine else "cardbi_p0_definer@%",
                access,
                definition,
            )
        )
    return _literal_relation(
        (
            "ROUTINE_SCHEMA",
            "ROUTINE_NAME",
            "ROUTINE_TYPE",
            "SECURITY_TYPE",
            "DEFINER",
            "SQL_DATA_ACCESS",
            "ROUTINE_DEFINITION",
        ),
        rows,
    )


def _metadata_sql(
    bodies: dict[str, str],
    *,
    columns: tuple[str, ...] = _FINAL_COLUMNS,
    prefixed: bool = False,
    descending: bool = False,
    changed_routine: str = "",
    security_type: str = "DEFINER",
    definer: str = "cardbi_p0_definer@%",
    missing_routine: str = "",
    wrong_access: bool = False,
) -> _PreflightMetadata:
    """Build only connection-local fixture tables in the literal test database."""
    statements = [
        "USE cardbi_test",
        "CREATE TEMPORARY TABLE cardbi_preflight_tables "
        "(TABLE_SCHEMA VARCHAR(64),TABLE_NAME VARCHAR(64))",
        "INSERT INTO cardbi_preflight_tables VALUES ('cardbi_test','alembic_version')",
        "CREATE TEMPORARY TABLE cardbi_preflight_version (version_num VARCHAR(32))",
        "INSERT INTO cardbi_preflight_version VALUES ('20261008_08')",
        "CREATE TEMPORARY TABLE cardbi_preflight_statistics "
        "(TABLE_SCHEMA VARCHAR(64),TABLE_NAME VARCHAR(64),INDEX_NAME VARCHAR(64),"
        "SEQ_IN_INDEX INT,COLUMN_NAME VARCHAR(64),SUB_PART INT,COLLATION VARCHAR(1),"
        "NON_UNIQUE INT,INDEX_TYPE VARCHAR(16),EXPRESSION TEXT,IS_VISIBLE VARCHAR(3))",
    ]
    for ordinal, column in enumerate(columns, 1):
        prefix = "16" if prefixed and ordinal == 1 else "NULL"
        order = "D" if descending and ordinal == 1 else "A"
        statements.append(
            "INSERT INTO cardbi_preflight_statistics VALUES "
            "('cardbi_test','p0_campaign_unit','ix_p0_campaign_unit_batch',"
            f"{ordinal},{_sql_text(column)},{prefix},'{order}',1,'BTREE',NULL,'YES')"
        )
    return _PreflightMetadata(
        ";\n".join(statements) + ";\n",
        _routine_relation(
            bodies,
            changed_routine=changed_routine,
            security_type=security_type,
            definer=definer,
            missing_routine=missing_routine,
            wrong_access=wrong_access,
        ),
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "valid",
        "no-journal",
        "checksum",
        "unreviewed",
        "complete-mixed",
        "target",
        "source",
        "grantee",
        "metadata",
        "duplicate-journal",
    ],
)
def test_revision10_pending_journal_allows_only_authored_transition(mutation):
    """Execute the production recovery predicate against session-local metadata."""
    from tests.integration.mysql.test_p0_current_authorization import _test_admin_sql

    _assert_pending_journal_result(
        _test_admin_sql(_pending_journal_sql(mutation)), mutation == "valid"
    )


def _assert_pending_journal_result(output: str, accepted: bool) -> None:
    assert output.splitlines() == ["fixture_ready", "1" if accepted else "0"]


def _pending_journal_sql(mutation: str) -> str:
    """Prepare the actual SQL fixture without opening a database connection."""
    import json
    from migrations.sql.p0_revision10 import render_routines
    from migrations.sql.p0_routine_install import body, digest, target_digest

    old, new = render_routines(legacy=True), render_routines()
    bodies = {name: body(sql) for name, sql in old.items()}
    changed = next(name for name in old if body(old[name]) != body(new[name]))
    bodies[changed] = body(new[changed])
    bodies["rebind_p0_execution_intent"] = body(new["rebind_p0_execution_intent"])
    bodies.pop("lock_p0_authorization_scope")  # interruption immediately after DROP
    snapshot = {
        "bodies": {name: digest(body(sql)) for name, sql in old.items()},
        "grants": [["validate_p0_source_start", "synthetic_operator", "%", "Execute,Grant"]],
    }
    if mutation == "source":
        snapshot["bodies"].pop("lock_p0_authorization_scope")
    if mutation == "grantee":
        snapshot["grants"][0][1] = "invalid'grantee"
    if mutation == "unreviewed":
        bodies[changed] = "BEGIN SELECT 'unreviewed'; END"
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    catalog = _routine_relation(
        bodies,
        changed_routine=changed,
        definer="root@localhost" if mutation == "metadata" else "cardbi_p0_definer@%",
    )
    values = [
        "20261013_10",
        "upgrade",
        "f" * 64 if mutation == "target" else target_digest(new),
        "f" * 64 if mutation == "checksum" else digest(encoded),
        encoded,
        "complete" if mutation == "complete-mixed" else "pending",
    ]
    columns = ("revision", "direction", "target_sha256", "snapshot_sha256", "snapshot", "status")
    # Literal derived rows are statement-local and can be referenced repeatedly.
    # A TEMPORARY table behind j still raises MySQL 1137, even with merge disabled.
    journal = _literal_relation(
        columns,
        []
        if mutation == "no-journal"
        else [tuple(values)] * (2 if mutation == "duplicate-journal" else 1),
    )
    program = (_ROOT / "docker/mysql/post-migration/00-cardbi-schema-preflight.sh").read_text(
        encoding="utf-8"
    )
    query = program.split("WITH old_routines AS (", 1)[1].split('\n")"', 1)[0]
    # Both repeatedly referenced sources must be literal relations: a CTE over
    # a TEMPORARY catalog still raises MySQL 1137 even with merge disabled.
    # Only metadata sources change, never the production decision expression.
    query = f"WITH catalog AS ({catalog}), old_routines AS (" + query
    for variable in ("legacy_routines", "revision10_routines"):
        inventory = program.split(variable + '="\n', 1)[1].split('\n"', 1)[0]
        query = query.replace("$" + variable, inventory)
    query = query.replace("$installed_revision", "20261009_09").replace(
        "$CARD_BI_DEV_DATABASE.p0_routine_install_journal", f"({journal}) AS journal_fixture"
    )
    query = query.replace("$CARD_BI_DEV_DATABASE", "cardbi_test").replace(
        "information_schema.ROUTINES", "catalog"
    )
    query = query.replace('\\"', '"').replace("\\$", "$")
    # Keep mysql's default header mode; pin its column name and assert all rows.
    query = query.removesuffix(";") + " AS fixture_ready;"
    return "USE cardbi_test;\nSET optimizer_switch='derived_merge=off';\n" + query


def _preflight_program(mode: str, metadata_sql: _PreflightMetadata) -> str:
    """Run the real gate before a marker standing in for destructive provisioning."""
    assert mode in {"existing", "final"}
    program = (_ROOT / "docker/mysql/post-migration/00-cardbi-schema-preflight.sh").read_text(
        encoding="utf-8"
    )
    assert program.count("readonly CARD_BI_DEV_DATABASE='cardbi_dev'") == 1
    program = program.replace(
        "readonly CARD_BI_DEV_DATABASE='cardbi_dev'", "readonly CARD_BI_DEV_DATABASE='cardbi_test'"
    )
    for original, temporary in (
        ("information_schema.TABLES", "cardbi_test.cardbi_preflight_tables"),
        ("information_schema.STATISTICS", "cardbi_test.cardbi_preflight_statistics"),
        ("$CARD_BI_DEV_DATABASE.alembic_version", "cardbi_test.cardbi_preflight_version"),
    ):
        assert original in program
        program = program.replace(original, temporary)
    program = re.sub(
        r"information_schema\.ROUTINES( r\b)?",
        lambda match: (
            "(" + metadata_sql.routine_relation + ")" + (match[1] or " AS fixture_routines")
        ),
        program,
    )
    assert "cardbi_dev" not in program
    wrapper = """
mysql() {
    [ "$#" -eq 5 ] || return 2
    [ "$1" = '--protocol=socket' ] || return 2
    [ "$2" = '--user=root' ] || return 2
    [ "$3" = '--batch' ] || return 2
    [ "$4" = '--skip-column-names' ] || return 2
    case "$5" in
        --execute=*) statement="${5#--execute=}" ;;
        *) return 2 ;;
    esac
    {
        printf '%s\n' "$static_metadata"
        printf '%s\n' "$statement"
    } | command mysql "$1" "$2" "$3" "$4"
}
"""
    # A successful gate reaches the marker; failed gates must exit before it.
    deployment = (
        "set -eu\nstatic_metadata="
        + shlex.quote(metadata_sql.setup_sql)
        + "\n"
        + wrapper
        + "(\n"
        + program
        + "\n)\nprintf '%s\\n' 'REVOKE_REACHED'\n"
    )
    return deployment


def _run_preflight(
    mode: str, metadata_sql: _PreflightMetadata
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "cardbi-mysql-84",
            "sh",
            "-c",
            'export CARDBI_MYSQL_ROOT_PASSWORD="$MYSQL_ROOT_PASSWORD"; exec sh -s -- "$1"',
            "cardbi-test-preflight",
            mode,
        ],
        # Windows text-mode pipes would send CRLF to sh; preserve LF bytes.
        input=_preflight_program(mode, metadata_sql).encode("utf-8"),
        capture_output=True,
        timeout=60,
        check=False,
    )


def _assert_passes(mode: str, metadata_sql: _PreflightMetadata) -> None:
    result = _run_preflight(mode, metadata_sql)
    assert result.returncode == 0, "final test schema was refused"
    assert result.stdout == b"REVOKE_REACHED\n"
    assert result.stderr == b""


def _assert_refused_before_revoke(mode: str, metadata_sql: _PreflightMetadata, drift: str) -> None:
    result = _run_preflight(mode, metadata_sql)
    assert result.returncode == 1, f"{drift} was accepted by {mode} preflight"
    assert result.stdout == b"", f"{drift} reached the revoke step"
    expected = (
        "cardbi P0 schema preflight failed\n"
        if mode == "existing"
        else "final cardbi schema preflight failed\n"
    )
    assert result.stderr == expected.encode("utf-8")


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_final_revision_08_preflight_allows_deployment(line_ending: str) -> None:
    """A final migration body must satisfy the independently pinned shell identity."""
    bodies = {name: body.replace("\n", line_ending) for name, body in _migration_bodies().items()}
    metadata = _metadata_sql(bodies)
    _assert_passes("existing", metadata)
    _assert_refused_before_revoke("final", metadata, "historical head is not final V2")


@pytest.mark.parametrize("mode", ["existing", "final"])
def test_same_named_stale_scope_blocks_deployment_before_revoke(mode: str) -> None:
    """Same names, index, security type and definer cannot certify old shared locks."""
    bodies = _migration_bodies()
    original = bodies["lock_p0_authorization_scope"]
    assert original.count("business_date=v_date FOR UPDATE;") == 2
    bodies["lock_p0_authorization_scope"] = original.replace(
        "business_date=v_date FOR UPDATE;", "business_date=v_date FOR SHARE;"
    )
    _assert_refused_before_revoke(mode, _metadata_sql(bodies), "shared-lock revision 08")


@pytest.mark.parametrize(
    "columns,prefixed,descending",
    [
        (
            ("institution_id", "source_resource_id", "business_date", "campaign_id", "ordinal"),
            False,
            False,
        ),
        (("source_resource_id", "institution_id", "business_date", "campaign_id"), False, False),
        (_FINAL_COLUMNS, True, False),
        (_FINAL_COLUMNS, False, True),
    ],
    ids=["wrong-order", "missing-column", "prefix", "descending"],
)
def test_batch_index_requires_exact_order_and_full_columns(
    columns: tuple[str, ...], prefixed: bool, descending: bool
) -> None:
    """Same-name indexes with changed order, extent, prefix or direction must fail."""
    metadata = _metadata_sql(
        _migration_bodies(), columns=columns, prefixed=prefixed, descending=descending
    )
    _assert_refused_before_revoke("existing", metadata, "wrong index")


@pytest.mark.parametrize("routine", sorted(_READING | _MODIFYING))
@pytest.mark.parametrize(
    "security,owner",
    [("INVOKER", "cardbi_p0_definer@%"), ("DEFINER", "root@localhost")],
    ids=["invoker", "different-definer"],
)
def test_authorization_gate_security_and_definer_are_exact(
    routine: str, security: str, owner: str
) -> None:
    """Unchanged bodies with the wrong execution authority must stop deployment."""
    metadata = _metadata_sql(
        _migration_bodies(), changed_routine=routine, security_type=security, definer=owner
    )
    _assert_refused_before_revoke("existing", metadata, f"wrong authority: {routine}")


@pytest.mark.parametrize(
    "routine,before,after",
    [
        ("validate_p0_current_authorization", "SET p_safe=0;", "SET p_safe=1;"),
        ("validate_p0_source_start", "SELECT v_safe authorized;", "SELECT 1 authorized;"),
        ("lock_p0_authorization_scope", "P0 campaign is missing", "P0 campaign is miss\ring"),
        ("validate_p0_affected_chains", "SET p_safe=0;", "SET p_safe=1;"),
        (
            "inspect_p0_readiness",
            "COALESCE(\n                 (SELECT COUNT(*)=1",
            "COALESCE(1 OR\n                 (SELECT COUNT(*)=1",
        ),
        ("inspect_p0_readiness_definition", "r.ROUTINE_DEFINITION", "'forged definition'"),
    ],
)
def test_same_named_authorization_body_drift_is_refused(
    routine: str, before: str, after: str
) -> None:
    """A security marker alone cannot certify unchanged authorization logic."""
    bodies = _migration_bodies()
    assert before in bodies[routine]
    bodies[routine] = bodies[routine].replace(before, after, 1)
    _assert_refused_before_revoke("existing", _metadata_sql(bodies), f"body drift: {routine}")


@pytest.mark.parametrize("mode", ["existing", "final"])
@pytest.mark.parametrize("routine", sorted(_READING | _MODIFYING))
def test_every_revision08_grant_target_must_exist_before_deployment(
    mode: str, routine: str
) -> None:
    metadata = _metadata_sql(_migration_bodies(), missing_routine=routine)
    _assert_refused_before_revoke(mode, metadata, f"missing grant target: {routine}")


@pytest.mark.parametrize("routine", sorted(_READING | _MODIFYING))
def test_every_revision08_dependency_requires_correct_data_access(routine: str) -> None:
    metadata = _metadata_sql(_migration_bodies(), changed_routine=routine, wrong_access=True)
    _assert_refused_before_revoke("existing", metadata, f"wrong data access: {routine}")
