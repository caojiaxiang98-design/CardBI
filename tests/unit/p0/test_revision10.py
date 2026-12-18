"""Offline migration rendering checks; real MySQL execution belongs to controller."""

import importlib


def test_revision10_readiness_body_matches_reviewed_python_pin() -> None:
    from migrations.sql.p0_revision10 import render_routines, body_digest
    from cardbi.p0.readiness_inventory import READINESS_BODY_SHA256

    assert body_digest(render_routines()["inspect_p0_readiness"]) == READINESS_BODY_SHA256


def test_revision10_is_additive_and_guards_downgrade_before_ddl() -> None:
    migration = importlib.import_module(
        "migrations.versions.20261013_10_smartbi_capability_binding"
    )
    assert migration.down_revision == "20261009_09"
    from migrations.sql.p0_revision10 import render_routines

    routines = render_routines()
    assert "p_capability_profile_sha256" in routines["create_p0_execution_intent"]
    assert "attestation_version=2" in routines["validate_p0_current_authorization"]
    assert "attestation_version=2" in routines["validate_p0_current_authorization_read_view"]
    assert "lock_p0_authorization_scope" in routines["rebind_p0_execution_intent"]
    assert "smartbi_extraction_attempt" in routines["rebind_p0_execution_intent"]
    assert "input_version" in routines["rebind_p0_execution_intent"]
    assert "20261013_10" in routines["inspect_p0_readiness"]


def test_new_capability_binding_is_in_all_intent_paths() -> None:
    from migrations.sql.p0_revision10 import render_routines

    routines = render_routines()
    for name in (
        "evaluate_p0_execution_intent",
        "attach_p0_source_evidence",
        "reconcile_p0_runtime_source",
        "reconcile_p0_registration_evidence",
        "inspect_p0_campaign_status",
    ):
        assert "capability_profile_sha256" in routines[name], name
    assert "p_cli_version='1.0.0'" not in "".join(routines.values())
