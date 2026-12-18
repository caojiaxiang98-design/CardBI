"""Offline function contracts; never capture a host or connect to MySQL/SmartBI."""

import json
import os
from pathlib import Path
import re
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.contract.test_p0_preflight_scripts import SCRIPTS, _function_body


CURRENT_SETTINGS = {
    "CARDBI_SMARTBI_CAPABILITY_PROFILE",
    "CARDBI_SMARTBI_CAPABILITY_PROFILE_SHA256",
    "CARDBI_SMARTBI_PROFILE_MODE",
    "CARDBI_SMARTBI_PROFILE_ROOT",
    "CARDBI_SMARTBI_ACCOUNT_KEY",
}


@pytest.mark.parametrize("custom", [False, True])
def test_task10_exact_fact_projection_binds_all_current_parameters(custom):
    from migrations.sql.p0_revision10 import render_routines
    from sqlalchemy import text
    from tests.integration.mysql.p0_capability_fixtures import BINDING
    from tests.integration.mysql.test_query_plans import _exact_intent_fact_projection

    binding = (
        replace(
            BINDING,
            capability_profile_sha256="8" * 64,
            profile_root_identity_sha256="9" * 64,
            profile_root_acl_sha256="a" * 64,
        )
        if custom
        else BINDING
    )
    routine = render_routines()["evaluate_p0_execution_intent"]
    sql, parameters = _exact_intent_fact_projection(routine, binding)
    assert not re.search(r"\b[vp]_[a-z0-9_]+\b", sql)
    assert parameters == {
        "capability_profile_id": "smartbi-native-query-v1",
        "capability_profile_sha256": ("8" if custom else "4") * 64,
        "profile_contract": "cli-existing-encrypted-profile-v1",
        "profile_root_identity_sha256": ("9" if custom else "5") * 64,
        "profile_root_acl_sha256": ("a" if custom else "6") * 64,
        "profile_mode": "managed-service",
    }
    assert set(text(sql)._bindparams) == {
        "intent",
        "campaign",
        "manifest",
        "ordinal",
        "cli_artifact",
        "cli_version",
        "created",
        *parameters,
    }
    original = re.search(
        r"SELECT COUNT\(\*\) INTO v_fact_count FROM p0_execution_intent i\s+"
        r"JOIN p0_campaign_unit u .*?i.source_limit IS NULL FOR SHARE;",
        routine,
        re.DOTALL,
    )[0]
    names = {
        "intent": "p_token",
        "campaign": "p_campaign",
        "manifest": "p_manifest",
        "ordinal": "v_ordinal",
        "cli_artifact": "p_cli_artifact",
        "cli_version": "p_cli_version",
        "created": "p_created",
        **{name: "p_" + name for name in parameters},
    }
    restored = re.sub(r":([a-z0-9_]+)\b", lambda match: names[match[1]], sql)
    assert restored == original.rstrip(";").replace("INTO v_fact_count", "")


@pytest.mark.parametrize(
    "mutation", ["lf", "crlf", "security", "definer", "access", "missing", "index", "body"]
)
@pytest.mark.parametrize("mode", ["existing", "final"])
def test_task10_full_preflight_has_no_repeated_temporary_routine_source(mutation, mode):
    from tests.integration.test_cardbi_test_schema_preflight import (
        _metadata_sql,
        _migration_bodies,
        _preflight_program,
    )

    bodies = _migration_bodies()
    name = "validate_p0_current_authorization"
    options = {}
    if mutation == "crlf":
        bodies = {key: value.replace("\n", "\r\n") for key, value in bodies.items()}
    elif mutation in {"security", "definer", "access"}:
        options["changed_routine"] = name
        options.update(
            {
                "security": {"security_type": "INVOKER"},
                "definer": {"definer": "root@localhost"},
                "access": {"wrong_access": True},
            }[mutation]
        )
    elif mutation == "missing":
        options["missing_routine"] = name
    elif mutation == "index":
        options["prefixed"] = True
    elif mutation == "body":
        bodies[name] = "BEGIN SELECT 'unreviewed'; END"
    metadata = _metadata_sql(bodies, **options)
    deployment = _preflight_program(mode, metadata)
    assert "CREATE TEMPORARY TABLE cardbi_preflight_routines" not in deployment
    assert "cardbi_test.cardbi_preflight_routines" not in deployment
    assert "INSERT INTO cardbi_preflight_routines" not in deployment
    assert 'command mysql "$1" "$2" "$3" "$4"' in deployment
    original = (
        SCRIPTS.parents[1] / "docker/mysql/post-migration/00-cardbi-schema-preflight.sh"
    ).read_text(encoding="utf-8")
    restored = deployment.replace(
        "(" + metadata.routine_relation + ") r", "information_schema.ROUTINES r"
    )
    restored = restored.replace(
        "(" + metadata.routine_relation + ") AS fixture_routines", "information_schema.ROUTINES"
    )
    original = original.replace(
        "readonly CARD_BI_DEV_DATABASE='cardbi_dev'", "readonly CARD_BI_DEV_DATABASE='cardbi_test'"
    )
    for before, after in (
        ("information_schema.TABLES", "cardbi_test.cardbi_preflight_tables"),
        ("information_schema.STATISTICS", "cardbi_test.cardbi_preflight_statistics"),
        ("$CARD_BI_DEV_DATABASE.alembic_version", "cardbi_test.cardbi_preflight_version"),
    ):
        original = original.replace(before, after)
    assert original in restored  # Complete production predicates and shell flow.
    rows = []
    for row in metadata.routine_relation.split("\nUNION ALL\n"):
        values = re.findall(r"CONVERT\(0x([0-9a-f]+) USING utf8mb4\) AS [A-Z_]+", row)
        assert len(values) == 7
        rows.append(tuple(bytes.fromhex(value).decode("utf-8") for value in values))
    assert {row[1]: row[-1] for row in rows} == {
        key: value for key, value in bodies.items() if key != options.get("missing_routine")
    }
    target = next((row for row in rows if row[1] == name), None)
    if target:
        assert target[3] == ("INVOKER" if mutation == "security" else "DEFINER")
        assert target[4] == ("root@localhost" if mutation == "definer" else "cardbi_p0_definer@%")
        assert target[5] == ("CONTAINS SQL" if mutation == "access" else "READS SQL DATA")


def _task10_fixture_tree(function):
    import ast
    import inspect
    import textwrap

    return ast.parse(textwrap.dedent(inspect.getsource(function)))


def test_task10_completeness_fixture_supplies_approved_binding():
    import ast
    from tests.integration.mysql import test_p0_campaign as cases
    from tests.integration.mysql.p0_capability_fixtures import BINDING

    tree = _task10_fixture_tree(
        cases.test_source_attachment_requires_exact_intent_cli_and_completeness_evidence
    )
    assignment = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "arguments"
    )
    namespace = dict(
        vars(cases),
        intent=SimpleNamespace(intent_token="a" * 64),
        source_unit_id=1,
        source_attempt_id=2,
        package_id=3,
    )
    arguments = eval(
        compile(ast.Expression(assignment.value), "attachment-fixture", "eval"), namespace
    )
    assert arguments.get("managed_binding") == BINDING


@pytest.mark.parametrize("owner", ["campaign", "authorization"])
def test_task10_current_fixture_routine_inventory_is_exact(owner):
    import ast
    from migrations.sql.p0_revision10 import render_routines
    from tests.integration.mysql import test_p0_campaign, test_p0_current_authorization

    function = (
        test_p0_campaign.test_p0_routines_use_the_isolated_test_definer
        if owner == "campaign"
        else test_p0_current_authorization.test_converged_roles_support_intent_attachments_and_operator_fact_workflow
    )
    tree = _task10_fixture_tree(function)
    expected = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Set)
        and any(
            isinstance(value, ast.Constant) and value.value == "create_p0_execution_intent"
            for value in node.elts
        )
    )
    inventory = eval(compile(ast.Expression(expected), "routine-inventory", "eval"))
    authored = set(render_routines())
    if owner == "campaign":
        authored.remove("record_smartbi_source_effect_resolution")
    assert inventory == authored


def test_task10_definer_intent_updates_are_exact_columns():
    import ast
    from tests.integration.mysql.test_p0_current_authorization import (
        test_converged_roles_support_intent_attachments_and_operator_fact_workflow as case,
    )

    node = next(
        node
        for node in ast.walk(_task10_fixture_tree(case))
        if isinstance(node, ast.Set)
        and any(
            isinstance(value, ast.Constant)
            and value.value == "smartbi_extraction_unit.updated_at_utc:UPDATE"
            for value in node.elts
        )
    )
    rights = eval(compile(ast.Expression(node), "column-inventory", "eval"))
    assert {value for value in rights if value.startswith("p0_execution_intent.")} == {
        f"p0_execution_intent.{name}:UPDATE"
        for name in (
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
        )
    }


@pytest.mark.parametrize("custom", [False, True])
def test_task10_renewal_uses_coherent_fifteen_parameter_approval(custom):
    from contextlib import nullcontext
    from datetime import datetime
    from tests.integration.mysql import test_p0_current_authorization as fixtures
    from tests.integration.mysql.p0_capability_fixtures import BINDING
    from cardbi.p0.contract import build_round3_manifest

    now = datetime(2026, 10, 17)
    calls = []

    class MemoryConnection:
        def exec_driver_sql(self, sql, arguments=None):
            if sql == "SELECT UTC_TIMESTAMP(6)":
                return SimpleNamespace(scalar_one=lambda: now)
            calls.append((sql, arguments))
            return SimpleNamespace(close=lambda: None)

    class MemoryEngine:
        def begin(self):
            return nullcontext(MemoryConnection())

        connect = begin

    manifest = build_round3_manifest()
    binding = replace(BINDING, profile_root_identity_sha256="9" * 64) if custom else BINDING
    artifact, version = ("d" * 64, "future-synthetic-2099.1") if custom else ("c" * 64, "1.0.0")
    decision = fixtures._renewal(
        MemoryEngine(),
        manifest,
        cli_artifact_sha256=artifact,
        cli_version=version,
        managed_binding=binding,
    )
    assert decision.approval_token == "a" * 64
    assert len(calls) == 1
    sql, arguments = calls[0]
    assert sql == "CALL record_p0_managed_node_approval(" + ",".join(["%s"] * 15) + ")"
    assert arguments == (
        "a" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "b" * 64,
        "c" * 64,
        artifact,
        version,
        *binding.mapping().values(),
        "ops.user",
        now,
    )


def test_task10_query_plan_fixture_binds_current_intent():
    import ast
    from tests.integration.mysql import test_query_plans as cases
    from tests.integration.mysql.p0_capability_fixtures import BINDING

    tree = _task10_fixture_tree(cases.test_p0_campaign_evidence_lookups_use_bounded_named_indexes)
    call = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "create_intent"
    )
    values = {
        item.arg: eval(compile(ast.Expression(item.value), "plan-setup", "eval"), vars(cases))
        for item in call.keywords
    }
    assert values == {
        "cli_artifact_sha256": "c" * 64,
        "cli_version": "1.0.0",
        "managed_binding": BINDING,
    }


def test_task10_supersession_hook_retains_harness_binding():
    import ast
    from tests.integration.p0.test_review_fixes import (
        test_superseded_readiness_tuple_rolls_back_intent_before_commit as case,
    )
    from tests.integration.mysql.p0_capability_fixtures import BINDING

    h = SimpleNamespace(
        _settings=SimpleNamespace(
            executable_sha256="d" * 64, approved_tool_version="future-synthetic-2099.1"
        ),
        managed_binding=replace(BINDING, profile_root_acl_sha256="9" * 64),
    )
    call = next(
        node
        for node in ast.walk(_task10_fixture_tree(case))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_renewal"
    )
    values = {
        item.arg: eval(compile(ast.Expression(item.value), "supersession-setup", "eval"), {"h": h})
        for item in call.keywords
    }
    assert values == {
        "cli_artifact_sha256": h._settings.executable_sha256,
        "cli_version": h._settings.approved_tool_version,
        "managed_binding": h.managed_binding,
    }


@pytest.mark.parametrize("change", ["approval_same", "approval_different"])
def test_task10_registration_invalidator_builds_current_approval(change):
    import ast
    from datetime import datetime
    from tests.integration.mysql import test_p0_registration_recovery as cases
    from tests.integration.mysql.p0_capability_fixtures import BINDING
    from cardbi.p0.contract import build_round3_manifest

    tree = _task10_fixture_tree(cases.test_ordinal_two_lost_ack_rechecks_current_authority)
    invalidator = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "invalidate"
    )
    branch = next(
        node
        for node in ast.walk(invalidator)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Call)
        and isinstance(node.test.func, ast.Attribute)
        and node.test.func.attr == "startswith"
    )
    calls = []

    class MemoryConnection:
        def exec_driver_sql(self, sql, arguments):
            calls.append((sql, arguments))
            return SimpleNamespace(close=lambda: None)

    manifest = build_round3_manifest()
    now = datetime(2026, 10, 17)
    namespace = dict(
        vars(cases),
        connection=MemoryConnection(),
        manifest=manifest,
        change=change,
        mysql_engine=object(),
        _database_now=lambda _: now,
    )
    exec(
        compile(ast.Module(body=branch.body, type_ignores=[]), "approval-invalidator", "exec"),
        namespace,
    )
    assert len(calls) == 1
    sql, arguments = calls[0]
    assert sql.count("%s") == len(arguments) == 15
    assert arguments == (
        "f" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "1" * 64,
        "c" * 64 if change == "approval_same" else "2" * 64,
        "c" * 64,
        "1.0.0",
        *BINDING.mapping().values(),
        "ops.user",
        now,
    )


def test_task10_provisioning_fixture_pins_current_deployment_boundary():
    from tests.integration.mysql.test_privileges import (
        test_provisioning_checks_existing_schema_before_any_revoke,
    )

    # This existing assertion-only case reads repository scripts; no DB fixture.
    test_provisioning_checks_existing_schema_before_any_revoke()


def test_current_privilege_caller_selects_current_projection_helper():
    """Execute the caller's actual projection import/call with a synthetic SQL result."""
    import ast
    import inspect
    import textwrap
    from tests.integration.mysql.test_privileges import (
        test_converged_readiness_operator_has_execute_without_business_or_version_select as caller,
    )
    from tests.integration.p0.test_readiness_sql_projection import _FIELDS10, _read_projection

    row = dict.fromkeys(_FIELDS10)
    row.update(schema_revision="20261013_10", schema_exact=1)

    class SyntheticConnection:
        def exec_driver_sql(self, sql, parameters):
            assert sql == "CALL inspect_p0_readiness(%s,%s)"
            assert len(parameters) == 2
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(all=lambda: [row]), close=lambda: None
            )

    tree = ast.parse(textwrap.dedent(inspect.getsource(caller)))
    statements = [
        node
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "tests.integration.p0.test_readiness_sql_projection"
        )
        or (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "projection"
                for target in node.targets
            )
        )
        or (
            isinstance(node, ast.Assert)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Subscript)
            and isinstance(node.test.left.value, ast.Name)
            and node.test.left.value.id == "projection"
        )
    ]
    assert len(statements) == 4
    namespace = {"connection": SyntheticConnection()}
    exec(
        compile(ast.Module(body=statements, type_ignores=[]), "current-projection-caller", "exec"),
        namespace,
    )
    assert namespace["projection"] == row
    # Historical default stays exact and must reject a current-head result.
    with pytest.raises(AssertionError):
        _read_projection(SyntheticConnection())


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("damage", ["none", "header", "missing", "extra", "truth"])
def test_pending_journal_result_requires_exact_header_and_single_truth(accepted, damage):
    from tests.integration.test_cardbi_test_schema_preflight import _assert_pending_journal_result

    truth = "1" if accepted else "0"
    output = f"fixture_ready\n{truth}\n"
    if damage == "header":
        output = output.replace("fixture_ready", "unexpected")
    elif damage == "missing":
        output = "fixture_ready\n"
    elif damage == "extra":
        output += truth + "\n"
    elif damage == "truth":
        output = f"fixture_ready\n{int(not accepted)}\n"
    if damage == "none":
        _assert_pending_journal_result(output, accepted)
    else:
        with pytest.raises(AssertionError):
            _assert_pending_journal_result(output, accepted)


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
def test_pending_journal_repeated_relations_have_no_temporary_dependency(mutation):
    from tests.integration.test_cardbi_test_schema_preflight import _pending_journal_sql

    sql = _pending_journal_sql(mutation)
    assert "TEMPORARY" not in sql
    assert "cardbi_preflight_" not in sql
    assert "information_schema.ROUTINES" not in sql
    assert "p0_routine_install_journal" not in sql
    assert "catalog AS (SELECT " in sql
    assert "AS journal_fixture" in sql

    # Compare the entire decision expression with the production expression;
    # only its metadata source and literal database/revision may differ.
    program = (
        SCRIPTS.parents[1] / "docker/mysql/post-migration/00-cardbi-schema-preflight.sh"
    ).read_text(encoding="utf-8")
    predicate = program.split("WITH old_routines AS (", 1)[1].split('\n")"', 1)[0]
    predicate = "SELECT IF(" + predicate.split("SELECT IF(", 1)[1]
    predicate = (
        predicate.replace("$installed_revision", "20261009_09")
        .replace("$CARD_BI_DEV_DATABASE", "cardbi_test")
        .replace("information_schema.ROUTINES", "catalog")
    )
    predicate = predicate.replace('\\"', '"').replace("\\$", "$")
    assert sql.endswith(predicate.removesuffix(";") + " AS fixture_ready;")


def _run_functions(program, environment=None):
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", program],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("CARDBI_")},
            **(environment or {}),
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "script,function,call",
    [
        ("capture-round3-host-baseline.ps1", "Get-CanonicalAttestationEvidence", "@{}"),
        ("verify-round3-preflight.ps1", "Invoke-CurrentCapture", " $env:CARDBI_P0_EVIDENCE_ROOT"),
        ("verify-round3-preflight.ps1", "Invoke-Readiness", "'synthetic-campaign'"),
    ],
)
def test_p0_children_receive_current_closed_configuration(tmp_path, script, function, call):
    source = (SCRIPTS / script).read_text(encoding="utf-8")
    body = _function_body(source, function).split("\ntry {", 1)[0]
    body = body.replace("$PSScriptRoot", "'" + str(SCRIPTS) + "'")
    # Populate synthetic configuration only, including historical keys as hostile ambient input.
    names = set(re.findall(r"CARDBI_[A-Z0-9_]+", source)) | CURRENT_SETTINGS
    environment = dict.fromkeys(names, "synthetic")
    artifact = tmp_path / "synthetic-python"
    artifact.write_bytes(b"synthetic")
    import hashlib

    environment.update(
        CARDBI_P0_EVIDENCE_ROOT=str(tmp_path),
        CARDBI_P0_ATTESTATION_PATH=str(artifact),
        CARDBI_P0_PYTHON_PATH=str(artifact),
        CARDBI_P0_PYTHON_SHA256=hashlib.sha256(b"synthetic").hexdigest(),
        CARDBI_P0_MANIFEST_SHA256="a" * 64,
    )
    program = (
        "$ErrorActionPreference='Stop';\n"
        + body
        + "\nfunction Test-ManagedPath { return $true }\n"
        + "function Test-Digest { return $true }\n"
        + "function Complete-P0($Code,$Reason) { throw $Reason }\n"
        + "function Invoke-BoundedProcess($File,$Arguments,$Environment) {\n"
        + "[Console]::WriteLine((ConvertTo-Json -Compress -InputObject @($Environment.Keys))); throw 'CAPTURED' }\n"
        + f"try {{ {function} {call} }} catch {{ if ($_.Exception.Message -ne 'CAPTURED') {{ throw }} }}; exit 0"
    )
    forwarded = set(_run_functions(program, environment))
    assert CURRENT_SETTINGS <= forwarded
    assert not forwarded & {
        "CARDBI_SMARTBI_TOOL_VERSION",
        "CARDBI_SMARTBI_USERNAME",
        "CARDBI_SMARTBI_PASSWORD",
        "CARDBI_SMARTBI_SERVER_URL",
        "CARDBI_UNRELATED_SECRET",
    }


@pytest.mark.parametrize(
    "revision,accepted", [("20261013_10", True), ("20261009_09", False), ("20261008_08", False)]
)
def test_test_schema_gate_requires_exact_current_revision(revision, accepted):
    source = (SCRIPTS / "verify-round3-preflight.ps1").read_text(encoding="utf-8")
    program = (
        "$ErrorActionPreference='Stop';\n"
        + _function_body(source, "Get-TestDatabaseSchemaEvidence")
        + _function_body(source, "Get-ExactCount")
        + f"\nfunction Invoke-MySql {{ return 'cardbi_test`t1`t{revision}`t{revision}'.Replace('`t',\"`t\") }}\n"
        + "function Complete-P0($Code,$Reason) { throw $Reason }\n"
        + "try { Get-TestDatabaseSchemaEvidence | ConvertTo-Json -Compress } "
        + "catch { @{rejected=$_.Exception.Message} | ConvertTo-Json -Compress }"
    )
    payload = _run_functions(program)
    if accepted:
        assert payload["schema_head"] == "20261013_10"
        assert payload["schema_head_exact"] is True
    else:
        assert payload == {"rejected": "TEST_SCHEMA_MISMATCH"}


@pytest.mark.parametrize(
    "version,accepted",
    [
        ("future release 2077+vendor", True),
        ("发行版 🚀", True),
        ("x" * 256, True),
        ("x" * 257, False),
        ("版" * 86, False),
        (" future release", False),
        ("future\nrelease", False),
        ("future\u2028release", False),
        ("file://private", False),
        ("client_secret=SET_FROM_APPROVED_SECRET_STORE", False),
        ("refreshToken:synthetic", False),
        ("account key\u2003=synthetic", False),
        ("1" * 16, False),
        (None, False),
        (42, False),
    ],
)
def test_wrapper_observed_version_is_bounded_non_sensitive_text(version, accepted):
    source = (SCRIPTS.parent / "smartbi/invoke-cardbi-extraction.ps1").read_text(encoding="utf-8")
    program = (
        _function_body(source, "Test-SafeObservedVersion")
        + "\n$value = ConvertFrom-Json -InputObject $env:CARDBI_TEST_VERSION; "
        + "Test-SafeObservedVersion $value | ConvertTo-Json -Compress"
    )
    assert _run_functions(program, {"CARDBI_TEST_VERSION": json.dumps(version)}) is accepted


@pytest.mark.parametrize(
    "mutation", ["none", "version", "artifact", "capability", "acl", "historical", "personal"]
)
def test_baseline_python_observes_held_artifact_and_current_profile(
    tmp_path, monkeypatch, capsys, mutation
):
    from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
    from cardbi.connector.smartbi.settings import SmartBiSettings
    import cardbi.connector.smartbi.bindings as bindings
    import cardbi.p0.profile_evidence as profile_evidence
    from cardbi.p0.attestation import ManagedNodeAttestation, ManagedNodeAttestationV2
    from tests.unit.p0.test_attestation import _values
    from tests.unit.p0.test_capability_binding import v2

    version = "future release 2077+vendor"
    attestation = ManagedNodeAttestationV2.create(
        **dict(_values(), cli_version=version), **v2().binding.mapping()
    )
    path = tmp_path / "synthetic-attestation.json"
    path.write_bytes(
        (
            ManagedNodeAttestation.create(**_values()) if mutation == "historical" else attestation
        ).to_json_bytes()
    )
    monkeypatch.setenv("CARDBI_P0_ATTESTATION_PATH", str(path))
    settings = SimpleNamespace(
        node_id=attestation.node_identity,
        executable_sha256=attestation.cli_artifact_sha256,
        approved_tool_version="unobserved",
        capability_profile_sha256=attestation.capability_profile_sha256,
        profile_mode=SimpleNamespace(
            value="personal-nonformal" if mutation == "personal" else "managed-service"
        ),
        tool_expires_at=attestation.cli_expires_at_utc,
        credential_expires_at=attestation.cli_expires_at_utc,
        raw_root=Path(attestation.raw_root),
        staging_root=Path(attestation.staging_root),
        temp_root=Path(attestation.temp_root),
    )
    monkeypatch.setattr(SmartBiSettings, "from_env", lambda: settings)
    observed = []
    artifact = SmartBiArtifactEvidence(
        "9" * 64 if mutation == "artifact" else attestation.cli_artifact_sha256,
        "other future release" if mutation == "version" else version,
        attestation.capability_profile_id,
        "9" * 64 if mutation == "capability" else attestation.capability_profile_sha256,
    )

    def inspect():
        observed.append(True)
        return artifact

    monkeypatch.setattr(bindings, "artifact_inspector", lambda _: SimpleNamespace(inspect=inspect))
    monkeypatch.setattr(bindings, "existing_profile", lambda _: object())
    monkeypatch.setattr(
        profile_evidence,
        "observe_profile_binding",
        lambda _profile, approved: (
            replace(approved, profile_root_acl_sha256="9" * 64) if mutation == "acl" else approved
        ),
    )
    source = (SCRIPTS / "capture-round3-host-baseline.ps1").read_text(encoding="utf-8")
    code = source.split("$python = @'\n", 1)[1].split("\n'@", 1)[0]
    if mutation == "none":
        exec(compile(code, "synthetic-baseline-contract", "exec"), {})
        payload = json.loads(capsys.readouterr().out)
        assert observed
        assert payload["observed_cli_version"] == version
        assert "unobserved" not in payload.values()
    else:
        with pytest.raises(ValueError):
            exec(compile(code, "synthetic-baseline-contract", "exec"), {})


@pytest.mark.parametrize("version", ["1.0.0", "future-synthetic-2099.1"])
def test_p0_input_fixture_publishes_verifiable_current_source_evidence(tmp_path, version):
    from dataclasses import fields
    from cardbi.ingestion.raw_manifest import SourceEvidenceV2, parse_source_evidence
    from cardbi.ingestion.raw_verifier import verify_raw_package, RawPackageVerificationError
    from cardbi.p0.ingestion import P0IngestionService
    from cardbi.p0.repository import P0ManagedRawInputEvidence
    from tests.integration.p0.test_input_commit import _raw, _row
    from tests.unit.p0.test_capability_binding import v2

    raw = _raw(tmp_path / "raw", [_row()], version=version)
    directory = tmp_path / "raw" / raw.relative_identity
    package = verify_raw_package(directory, 1, 1_000_000)
    assert package.manifest.extractor_type == "smartbi_cli"
    source = parse_source_evidence((directory / "source-evidence.json").read_bytes())
    assert type(source) is SourceEvidenceV2
    assert source.executable_sha256 == "c" * 64
    assert source.reported_version == version
    bound = P0ManagedRawInputEvidence(
        **{field.name: getattr(raw, field.name) for field in fields(raw)},
        managed_binding=replace(
            v2().binding, capability_profile_sha256=source.capability_profile_sha256
        ),
        cli_artifact_sha256="c" * 64,
        cli_version=version,
    )
    P0IngestionService._validate_package(bound, package)
    for drift in (
        {"cli_artifact_sha256": "d" * 64},
        {"cli_version": "different future release"},
        {"managed_binding": replace(bound.managed_binding, capability_profile_sha256="d" * 64)},
    ):
        with pytest.raises(RawPackageVerificationError):
            P0IngestionService._validate_package(replace(bound, **drift), package)


def test_launch_rollback_fixture_accepts_authored_alembic_head():
    """Exercise the fixture's version comparison without opening a DB connection."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from tests.integration.mysql.test_launch_transaction import (
        test_completed_launch_migration_survives_a_later_dml_rollback as launch_case,
    )

    current_head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()

    class SyntheticConnection:
        def exec_driver_sql(self, sql):
            assert sql in {"SELECT 1", "SELECT version_num FROM alembic_version"}
            return SimpleNamespace(scalar_one=lambda: current_head)

        def rollback(self):
            pass

    def upgrade(target):
        assert target == "head"

    launch_case(SyntheticConnection(), upgrade)


@pytest.mark.parametrize("revision10", [False, True], ids=["historical08", "current10"])
@pytest.mark.parametrize(
    "mutation", ["none", "missing", "extra", "access", "definer", "security", "parameters"]
)
def test_migration_fixture_checks_exact_revision_specific_routines(revision10, mutation):
    from tests.integration.mysql.test_migrations import _assert_p0_routines

    modifying = (
        "reconcile_p0_runtime_source authorize_p0_dispatch reconcile_p0_registration_evidence "
        "evaluate_p0_execution_intent recover_p0_execution_intent lock_p0_authorization_scope "
        "validate_p0_source_start record_smartbi_source_effect_resolution "
        "create_p0_execution_intent attach_p0_source_evidence attach_p0_input_evidence "
        "record_p0_managed_node_approval record_p0_continuation"
    ).split()
    reading = (
        "validate_p0_affected_chains_read_view validate_p0_current_authorization_read_view "
        "assert_p0_downgrade_safe validate_p0_affected_chains validate_p0_current_authorization "
        "inspect_p0_continuation_decision inspect_p0_readiness inspect_p0_readiness_definition "
        "inspect_p0_campaign_status inspect_p0_campaign_report"
    ).split()
    if revision10:
        modifying.append("rebind_p0_execution_intent")
        reading.append("inspect_p0_rebound_intent")
    rows = [
        (name, "cardbi_test@%", "DEFINER", access)
        for names, access in ((modifying, "MODIFIES SQL DATA"), (reading, "READS SQL DATA"))
        for name in names
    ]
    if mutation == "missing":
        rows.pop()
    elif mutation == "extra":
        rows.append(("unexpected_p0_reader", "cardbi_test@%", "DEFINER", "READS SQL DATA"))
    elif mutation in {"access", "definer", "security"}:
        row = list(rows[-1])
        index, value = {
            "access": (3, "MODIFIES SQL DATA"),
            "definer": (1, "unexpected@%"),
            "security": (2, "INVOKER"),
        }[mutation]
        row[index] = value
        rows[-1] = tuple(row)

    class SyntheticConnection:
        def exec_driver_sql(self, sql):
            if "FROM information_schema.routines" in sql:
                return SimpleNamespace(all=lambda: rows)
            assert "FROM information_schema.parameters" in sql
            return SimpleNamespace(scalar_one=lambda: int(mutation == "parameters"))

    if mutation == "none":
        _assert_p0_routines(SyntheticConnection(), revision10=revision10)
    else:
        with pytest.raises(AssertionError):
            _assert_p0_routines(SyntheticConnection(), revision10=revision10)
