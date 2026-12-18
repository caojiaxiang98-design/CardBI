"""Offline deployment contracts; synthetic shell client only, never a database."""

from pathlib import Path
import os
import re
import shutil
import subprocess

import pytest

from migrations.sql.p0_revision10 import render_routines, body_digest

ROOT = Path(__file__).resolve().parents[2]
PREFLIGHT = ROOT / "docker/mysql/post-migration/00-cardbi-schema-preflight.sh"
GRANTS = ROOT / "docker/mysql/post-migration/02-cardbi-runtime-grants.sh"
INIT = ROOT / "docker/mysql/init/01-cardbi-init.sh"
SYNTHETIC_CREDENTIAL = "synthetic-" + "password-not-a-credential"
REBIND_COLUMNS = {
    "intent_token",
    "approval_token",
    "readiness_sha256",
    "attestation_version",
    "cli_artifact_sha256",
    "cli_version",
    "capability_profile_id",
    "capability_profile_sha256",
    "profile_contract",
    "profile_root_identity_sha256",
    "profile_root_acl_sha256",
    "profile_mode",
    "created_at_utc",
}


def test_final_preflight_pins_all25_authored_revision10_routines() -> None:
    script = PREFLIGHT.read_text(encoding="utf-8")
    assert "20261013_10" in script
    for name, sql in render_routines().items():
        assert re.search(rf"'{name}'[^\n]*'{body_digest(sql)}'", script), name
    assert "required_routine_count=25" in script
    assert "\"$MODE\" = 'final'" in script
    assert "COLUMN_TYPE" in script and "ORDINAL_POSITION" in script


def test_historical_upgrade_audits_all_frozen23_bodies() -> None:
    script = PREFLIGHT.read_text(encoding="utf-8")
    for name, sql in render_routines(legacy=True).items():
        assert re.search(rf"'{name}'[^\n]*'{body_digest(sql)}'", script), name


@pytest.mark.parametrize("revision", ["20261008_08", "20261009_09", "20261013_10"])
def test_historical_role_fixture_never_grants_absent_revision10_objects(revision):
    from tests.integration.mysql.test_p0_current_authorization import _historical_role_grants

    sql = GRANTS.read_text(encoding="utf-8").split("<<SQL\n", 1)[1].rsplit("\nSQL", 1)[0]
    historical = _historical_role_grants(sql, revision)
    for marker in (
        ".rebind_p0_execution_intent",
        ".inspect_p0_rebound_intent",
        "GRANT UPDATE (intent_token,approval_token",
    ):
        assert (marker in historical) is (revision == "20261013_10")
    assert ".p0_routine_install_journal" not in historical
    if revision == "20261008_08":
        assert "assert_report_downgrade_safe" not in historical
        assert "$REPORT_DEFINER_ACCOUNT" not in historical


def test_recovery_preflight_pins_target_digests_and_closes_journal_permissions():
    from migrations.sql.p0_routine_install import target_digest

    script = PREFLIGHT.read_text(encoding="utf-8")
    assert target_digest(render_routines()) in script
    assert target_digest(render_routines(legacy=True)) in script
    assert "snapshot_sha256)=SHA2" in script
    assert "cardbi routine recovery journal preflight failed" in script
    for account in (
        "COLLECTOR_ACCOUNT",
        "INGESTION_ACCOUNT",
        "OPERATOR_ACCOUNT",
        "P0_DEFINER_ACCOUNT",
    ):
        assert not re.search(
            rf"GRANT[^;]*p0_routine_install_journal[^;]*TO '\${account}'",
            GRANTS.read_text(encoding="utf-8"),
        )


def test_runtime_roles_have_no_system_metadata_or_grant_delegation() -> None:
    script = GRANTS.read_text(encoding="utf-8")
    for account in (
        "COLLECTOR_ACCOUNT",
        "INGESTION_ACCOUNT",
        "OPERATOR_ACCOUNT",
        "API_READ_ACCOUNT",
        "P0_DEFINER_ACCOUNT",
        "REPORT_DEFINER_ACCOUNT",
    ):
        grants = re.findall(rf"GRANT\s+[^;]+TO '\${account}'@'%'[^;]*;", script)
        assert grants
        assert all(
            "mysql.procs_priv" not in grant
            and "GRANT OPTION" not in grant
            and "SHOW_ROUTINE" not in grant
            for grant in grants
        )


def test_isolated_test_prerequisites_do_not_add_business_schema_rights() -> None:
    script = INIT.read_text(encoding="utf-8")
    assert not re.search(r"GRANT[^;]+TO '\$TEST_ACCOUNT'@'%'\s+WITH GRANT OPTION", script)
    assert not re.search(r"GRANT[^;]+ON \$CARD_BI_DEV_DATABASE[^;]+TO '\$TEST_ACCOUNT'", script)


@pytest.mark.parametrize("path", [PREFLIGHT, GRANTS, INIT])
def test_deployment_shell_syntax_is_valid_without_executing_it(path: Path) -> None:
    result = subprocess.run(
        [_shell(), "-n"],
        input=path.read_bytes().replace(b"\r\n", b"\n"),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_rebind_is_column_limited_and_operator_execute_only() -> None:
    script = GRANTS.read_text(encoding="utf-8")
    update = re.search(
        r"GRANT UPDATE\s*\(([^)]+)\)\s+ON \$CARD_BI_DEV_DATABASE.p0_execution_intent\s+TO '\$P0_DEFINER_ACCOUNT'",
        script,
    )
    assert update is not None
    assert {name.strip() for name in update[1].split(",")} == REBIND_COLUMNS
    assert (
        "GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.rebind_p0_execution_intent TO '$OPERATOR_ACCOUNT'@'%';"
        in script
    )
    for account in ("COLLECTOR_ACCOUNT", "INGESTION_ACCOUNT", "OPERATOR_ACCOUNT"):
        assert not re.search(
            rf"GRANT[^;]*UPDATE[^;]*p0_execution_intent[^;]*TO '\${account}'", script
        )
    assert "REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$P0_DEFINER_ACCOUNT'@'%';" in script
    assert script.index(
        "REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$OPERATOR_ACCOUNT'"
    ) < script.index(
        "PROCEDURE $CARD_BI_DEV_DATABASE.rebind_p0_execution_intent TO '$OPERATOR_ACCOUNT'"
    )


def test_migration_grant_preservation_metadata_is_read_only_and_window_limited() -> None:
    script = INIT.read_text(encoding="utf-8")
    assert "GRANT SHOW_ROUTINE ON *.* TO '$MIGRATION_ACCOUNT'@'%';" in script
    assert re.search(
        r"GRANT SELECT\s*\(Db,Routine_name,Routine_type,User,Host,Proc_priv\)\s+ON mysql.procs_priv\s+TO '\$MIGRATION_ACCOUNT'",
        script,
    )
    assert not re.search(r"GRANT[^;]*(?:UPDATE|INSERT|DELETE)[^;]*ON mysql\.procs_priv", script)
    final = GRANTS.read_text(encoding="utf-8")
    for name in (
        "reconcile_p0_registration_evidence",
        "assert_p0_downgrade_safe",
        "assert_report_downgrade_safe",
    ):
        assert (
            f"GRANT EXECUTE ON PROCEDURE $CARD_BI_DEV_DATABASE.{name} TO '$MIGRATION_ACCOUNT'@'%';"
            in final
        )
    assert not re.search(
        r"GRANT[^;]*(?:SHOW_ROUTINE|mysql\.procs_priv|p0_routine_install_journal|WITH GRANT OPTION)[^;]*;",
        final,
    )
    assert not re.search(r"GRANT EXECUTE ON \$CARD_BI_DEV_DATABASE\.\*", final)


def _shell() -> str:
    git = shutil.which("git")
    if git:
        git_bash = Path(git).resolve().parents[1] / "bin/bash.exe"
        if git_bash.exists():
            return str(git_bash)
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("POSIX shell unavailable")
    return shell


@pytest.mark.parametrize(
    "revision,mode,gate,success",
    [
        ("20261013_10", "final", "1", True),
        ("20261013_10", "existing", "1", True),
        ("20261013_10", "final", "0", False),
        ("20261008_08", "final", "1", False),
        ("20261009_09", "final", "1", False),
        ("20261008_08", "existing", "1", True),
        ("20261009_09", "existing", "1", True),
        ("invalid", "existing", "1", False),
    ],
)
def test_preflight_flow_stops_before_convergence_on_drift(revision, mode, gate, success) -> None:
    program = PREFLIGHT.read_text(encoding="utf-8")
    # This stub cannot invoke a client. Real SQL evaluation stays with controller.
    stub = f"""
mysql() {{
    case "$*" in
      *information_schema.TABLES*alembic_version*) printf '1\\n' ;;
      *MAX\\(version_num\\)*) printf '{revision}\\n' ;;
      *) printf '{gate}\\n' ;;
    esac
}}
"""
    result = subprocess.run(
        [_shell(), "-s", "--", mode],
        input=(
            stub + "\n(\n" + program + "\n) || exit $?\nprintf 'CONVERGENCE_REACHED\\n'\n"
        ).encode(),
        capture_output=True,
        timeout=10,
        check=False,
        env={**os.environ, "CARDBI_MYSQL_ROOT_PASSWORD": SYNTHETIC_CREDENTIAL},
    )
    assert result.returncode in {0, 1}, result.stderr
    assert (result.returncode == 0) is success, result.stderr
    assert (b"CONVERGENCE_REACHED" in result.stdout) is success


@pytest.mark.parametrize("revision", ["20261009_09", "20261013_10"])
@pytest.mark.parametrize("inventory_exact", [True, False])
def test_empty_journal_falls_through_to_revision_matched_inventory(revision, inventory_exact):
    program = PREFLIGHT.read_text(encoding="utf-8")
    count = 23 if revision == "20261009_09" else 25
    stub = f"""
mysql() {{
    case "$*" in
      *information_schema.TABLES*alembic_version*) printf '1\\n' ;;
      *MAX\\(version_num\\)*) printf '{revision}\\n' ;;
      *information_schema.TABLES*p0_routine_install_journal*) printf '1\\n' ;;
      *'SELECT COUNT(*) FROM cardbi_dev.p0_routine_install_journal;'*) printf '0\\n' ;;
      *'WITH old_routines AS'*) printf 'UNEXPECTED_RECOVERY_QUERY\\n' ;;
      *'WITH expected_routines AS'*)
        case "$*" in
          *'COUNT(*)={count} FROM information_schema.ROUTINES'*) printf '{int(inventory_exact)}\\n' ;;
          *) printf 'WRONG_REVISION_INVENTORY\\n' ;;
        esac ;;
      *) printf '1\\n' ;;
    esac
}}
"""
    result = subprocess.run(
        [_shell(), "-s", "--", "existing"],
        input=(
            stub + "\n(\n" + program + "\n) || exit $?\nprintf 'CONVERGENCE_REACHED\\n'\n"
        ).encode(),
        capture_output=True,
        timeout=10,
        check=False,
        env={**os.environ, "CARDBI_MYSQL_ROOT_PASSWORD": SYNTHETIC_CREDENTIAL},
    )
    assert result.returncode == (0 if inventory_exact else 1), result.stderr
    assert (b"CONVERGENCE_REACHED" in result.stdout) is inventory_exact
