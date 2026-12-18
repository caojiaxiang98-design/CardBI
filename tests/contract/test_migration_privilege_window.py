"""Inspect real shell-emitted grants offline; never invoke a database client."""

import os
from pathlib import Path
import re
import subprocess

import pytest

from tests.contract.test_revision10_deployment import _shell


ROOT = Path(__file__).resolve().parents[2]
INIT = ROOT / "docker/mysql/init/01-cardbi-init.sh"
POST = ROOT / "docker/mysql/post-migration/02-cardbi-runtime-grants.sh"


def _emitted_sql(path: Path, *, preflight_ok: bool = True) -> subprocess.CompletedProcess:
    program = path.read_text(encoding="utf-8")
    # Replace only the external preflight dependency. mysql is a shell function
    # that copies stdin to stdout, so neither SQL nor a real client can execute.
    program = program.replace(
        "/bin/sh /cardbi-post-migration/00-cardbi-schema-preflight.sh final",
        "cardbi_schema_preflight final",
    )
    stub = f"""
mysql() {{
    while IFS= read -r line; do printf '%s\\n' "$line"; done
}}
cardbi_schema_preflight() {{ return {0 if preflight_ok else 1}; }}
"""
    return subprocess.run(
        [_shell(), "-s"],
        input=(stub + program).encode(),
        capture_output=True,
        timeout=10,
        check=False,
        env={
            **os.environ,
            **{
                f"CARDBI_MYSQL_{role}_PASSWORD": "synthetic_" + "x" * 40
                for role in (
                    "ROOT",
                    "MIGRATION",
                    "INGESTION",
                    "COLLECTOR",
                    "OPERATOR",
                    "API_READ",
                    "TEST",
                )
            },
        },
    )


def _statements(path: Path) -> list[str]:
    result = _emitted_sql(path)
    assert result.returncode == 0, result.stderr
    sql = re.sub(r"(?m)^\s*#.*$", "", result.stdout.decode())
    return [" ".join(statement.split()) for statement in sql.split(";") if statement.strip()]


def _grants(statements: list[str], account: str) -> set[str]:
    return {
        statement
        for statement in statements
        if statement.startswith("GRANT ") and f"TO '{account}'@'%'" in statement
    }


def test_test_baseline_never_delegates_its_schema_privileges() -> None:
    grants = _grants(_statements(INIT), "cardbi_test")
    assert "GRANT ALL PRIVILEGES ON cardbi_test.* TO 'cardbi_test'@'%'" in grants
    assert all("GRANT OPTION" not in grant for grant in grants), grants
    assert grants == {
        "GRANT ALL PRIVILEGES ON cardbi_test.* TO 'cardbi_test'@'%'",
        "GRANT SELECT (Db,Routine_name,Routine_type,User,Host,Proc_priv) "
        "ON mysql.procs_priv TO 'cardbi_test'@'%'",
    }


def test_post_convergence_migration_grants_match_approved_maintenance_boundary() -> None:
    grants = _grants(_statements(POST), "cardbi_migration")
    expected = {
        "GRANT CREATE, ALTER, DROP, INDEX, REFERENCES, CREATE ROUTINE, ALTER ROUTINE "
        "ON cardbi_dev.* TO 'cardbi_migration'@'%'",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON cardbi_dev.alembic_version "
        "TO 'cardbi_migration'@'%'",
        *{
            f"GRANT SELECT ON cardbi_dev.{table} TO 'cardbi_migration'@'%'"
            for table in (
                "smartbi_extraction_unit",
                "smartbi_extraction_attempt",
                "smartbi_package",
                "smartbi_extraction_checkpoint",
                "smartbi_source_effect_resolution",
                "ingestion_batch",
                "ingestion_attempt",
                "input_version",
                "p0_execution_intent",
            )
        },
        *{
            f"GRANT SELECT, INSERT ON cardbi_dev.{table} TO 'cardbi_migration'@'%'"
            for table in ("p0_campaign", "p0_campaign_unit")
        },
        *{
            f"GRANT EXECUTE ON PROCEDURE cardbi_dev.{routine} TO 'cardbi_migration'@'%'"
            for routine in (
                "reconcile_p0_registration_evidence",
                "assert_p0_downgrade_safe",
                "assert_report_downgrade_safe",
            )
        },
    }
    assert grants == expected


@pytest.mark.parametrize(
    "forbidden",
    [
        "GRANT OPTION",
        "SET_ANY_DEFINER",
        "SHOW_ROUTINE",
        "mysql.procs_priv",
        "p0_routine_install_journal",
        "p0_managed_node_approval",
        "p0_continuation_audit",
        "validate_p0_source_start",
        "authorize_p0_dispatch",
    ],
)
def test_post_closes_migration_window_powers(forbidden: str) -> None:
    grants = _grants(_statements(POST), "cardbi_migration")
    assert all(forbidden not in grant for grant in grants), grants


def test_bootstrap_keeps_empty_install_and_receipt_recovery_window() -> None:
    grants = _grants(_statements(INIT), "cardbi_migration")
    assert {
        "GRANT CREATE, SELECT, INSERT, UPDATE, DELETE "
        "ON cardbi_dev.p0_routine_install_journal TO 'cardbi_migration'@'%'",
        "GRANT SET_ANY_DEFINER ON *.* TO 'cardbi_migration'@'%'",
        "GRANT SHOW_ROUTINE ON *.* TO 'cardbi_migration'@'%'",
        "GRANT SELECT (Db,Routine_name,Routine_type,User,Host,Proc_priv) "
        "ON mysql.procs_priv TO 'cardbi_migration'@'%'",
        "GRANT EXECUTE, ALTER ROUTINE ON cardbi_dev.* TO 'cardbi_migration'@'%' WITH GRANT OPTION",
    } <= grants
    assert all("mysql.procs_priv" not in grant or "GRANT SELECT (" in grant for grant in grants)


def test_post_revokes_previous_migration_powers_before_rebuilding_grants() -> None:
    statements = _statements(POST)
    revoke = statements.index("REVOKE ALL PRIVILEGES, GRANT OPTION FROM 'cardbi_migration'@'%'")
    assert all(
        index > revoke
        for index, statement in enumerate(statements)
        if statement in _grants(statements, "cardbi_migration")
    )


def test_failed_final_preflight_emits_no_grant_or_revoke() -> None:
    result = _emitted_sql(POST, preflight_ok=False)
    assert result.returncode == 1
    assert result.stdout == b""
