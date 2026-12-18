"""Production adapter plus MySQL: invalid audits never cause a second fake CLI call."""

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from alembic.config import Config

import pytest

from cardbi.connector import ExtractionStatus
from cardbi.connector.smartbi.ledger import _ExtractionLedgerRepository
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)
from cardbi.persistence.errors import SafePersistenceError
from .conftest import _upgrade_test_schema


_P0_TABLES = (
    "p0_continuation_audit",
    "p0_execution_intent",
    "p0_managed_node_approval",
    "p0_campaign_unit",
    "p0_campaign",
)


def _strip_revision08_schema(connection) -> None:
    routines = connection.exec_driver_sql(
        "SELECT routine_name FROM information_schema.routines "
        "WHERE routine_schema=DATABASE() AND "
        "(LOCATE('p0',routine_name)>0 OR routine_name='record_smartbi_source_effect_resolution')"
    ).scalars()
    for routine in routines:
        assert str(routine).replace("_", "").isalnum()
        connection.exec_driver_sql(f"DROP PROCEDURE `{routine}`")
    for table in _P0_TABLES:
        connection.exec_driver_sql(f"DROP TABLE `{table}`")
    indexes = connection.exec_driver_sql(
        "SELECT index_name,GROUP_CONCAT(column_name ORDER BY seq_in_index) "
        "FROM information_schema.statistics WHERE table_schema=DATABASE() "
        "AND table_name='smartbi_package' GROUP BY index_name"
    ).all()
    if not any(
        name != "uq_uq_smartbi_package_unit_attempt_target"
        and str(columns).split(",")[:2] == ["unit_id", "attempt_id"]
        for name, columns in indexes
    ):
        connection.exec_driver_sql(
            "CREATE INDEX ix_smartbi_package_attempt_restore "
            "ON smartbi_package (unit_id,attempt_id)"
        )
    connection.exec_driver_sql(
        "ALTER TABLE smartbi_package "
        "DROP INDEX uq_uq_smartbi_package_unit_attempt_target, "
        "DROP CHECK ck_ck_smartbi_package_verified_counts, "
        "DROP COLUMN cli_row_count, DROP COLUMN cli_total_rows, "
        "DROP COLUMN parsed_row_count, DROP COLUMN manifest_raw_row_count"
    )


@pytest.mark.parametrize("attack", ["prewrite", "stale"])
def test_audit_attack_keeps_fake_source_counter_at_one(adapter_harness, monkeypatch, attack):
    original = _ExtractionLedgerRepository.mark_source_effect_active
    evidence_seen = []

    def activate(repository, lease, attempt, now):
        evidence = ProcessAbsenceEvidence(
            identity=lease.identity,
            unit_id=lease.unit_id,
            attempt_id=attempt,
            source_effect_generation=1,
            operator_identity="ops.test@example.internal",
            evidence_reference="urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000",
            evidence_sha256="b" * 64,
            observed_at_utc=now,
            reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
        )
        operator = SourceEffectResolutionOperator(adapter_harness.engine)
        if attack == "prewrite":
            with pytest.raises(SafePersistenceError):
                operator.record(evidence, now)
        else:
            # A previous effect of this attempt was adjudicated before a new activation.
            original(repository, lease, attempt, now - timedelta(seconds=2))
            repository.mark_source_effect_unknown(lease, attempt, now - timedelta(seconds=1))
            operator.record(evidence, now)
            with adapter_harness.engine.begin() as connection:
                connection.exec_driver_sql(
                    "UPDATE smartbi_extraction_attempt SET source_effect_state='none' WHERE attempt_id=%s",
                    (attempt,),
                )
        # An identical clock value cannot make an older generation authoritative.
        generation = original(repository, lease, attempt, now)
        evidence_seen.append(evidence)
        return generation

    monkeypatch.setattr(_ExtractionLedgerRepository, "mark_source_effect_active", activate)
    # Simulate failure to durably confirm process absence at the ledger boundary.
    monkeypatch.setattr(
        _ExtractionLedgerRepository,
        "mark_source_effect_stopped",
        _ExtractionLedgerRepository.mark_source_effect_unknown,
    )
    first = adapter_harness.extract("authentication_failure", run_id="breaker-first")
    assert first.result.status is ExtractionStatus.FAILED
    assert first.invocations == 1
    adapter_harness._clock.advance(60)
    second = adapter_harness.extract("valid", run_id="breaker-second")
    assert second.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert second.invocations == 1
    assert len(evidence_seen) == 1
    evidence = evidence_seen[0]
    with pytest.raises(SafePersistenceError):
        SourceEffectResolutionOperator(adapter_harness.engine).record(
            replace(evidence, source_effect_generation=3, observed_at_utc=adapter_harness._clock()),
            adapter_harness._clock(),
        )
    third = adapter_harness.extract("valid", run_id="breaker-third")
    assert third.invocations == 1
    assert third.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"


def test_old04_upgrade_blocks_second_fake_invocation(adapter_harness):
    first = adapter_harness.extract("authentication_failure", run_id="old04-first")
    assert first.invocations == 1
    assert first.result.status is ExtractionStatus.FAILED
    # Reproduce an already-applied old 04, including its unsafe failed=>stopped
    # inference. This is a disposable synthetic test schema, not a downgrade.
    with adapter_harness.engine.connect() as connection:
        _strip_revision08_schema(connection)
        connection.exec_driver_sql("DROP TABLE smartbi_source_effect_resolution")
        connection.exec_driver_sql(
            "ALTER TABLE smartbi_extraction_attempt DROP COLUMN source_effect_generation"
        )
        connection.exec_driver_sql(
            "ALTER TABLE smartbi_extraction_attempt DROP COLUMN source_effect_unknown_at_utc"
        )
        connection.exec_driver_sql(
            "ALTER TABLE smartbi_extraction_attempt DROP CHECK ck_smartbi_launch_identity, "
            "DROP COLUMN source_launch_id, DROP COLUMN source_launch_pid, "
            "DROP COLUMN source_launched_at_utc"
        )
        connection.exec_driver_sql("UPDATE alembic_version SET version_num='20261007_04'")
        connection.commit()
        assert (
            connection.exec_driver_sql(
                "SELECT source_effect_state FROM smartbi_extraction_attempt"
            ).scalar_one()
            == "stopped"
        )
        connection.commit()
        config = Config(str(Path(__file__).resolve().parents[3] / "alembic.ini"))
        config.attributes["connection"] = connection
        _upgrade_test_schema(connection, config)
        assert connection.exec_driver_sql(
            "SELECT source_effect_state,source_effect_generation FROM smartbi_extraction_attempt"
        ).one() == ("unknown", 2)
    adapter_harness._clock.advance(60)
    second = adapter_harness.extract("valid", run_id="old04-second")
    assert second.invocations == 1
    assert second.result.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
