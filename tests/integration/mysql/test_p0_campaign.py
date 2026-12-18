"""MySQL integration proof for durable Round 3 P0 campaign evidence."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from collections.abc import Generator
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import hashlib
from threading import Barrier, Event
from typing import Any

import pymysql
from pymysql.err import OperationalError as PyMySqlOperationalError
import pytest
from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from cardbi.p0.contract import P0CampaignManifest, build_round3_manifest
from cardbi.p0.repository import (
    P0CampaignEvidence,
    P0CampaignConflictError,
    P0CampaignIntegrityError,
    P0CampaignRepository,
    P0CampaignStoppedError,
    P0ContinuationDecision,
    P0EvidenceState,
    P0ExecutionIntent,
    P0UnitEvidence,
)
from cardbi.connector.smartbi.ledger import (
    AttemptIdentity,
    AttemptKind,
    PackageConflictError,
    UnitIdentity,
    _ExtractionLedgerRepository,
)


from tests.integration.mysql.p0_capability_fixtures import (
    BINDING,
    BINDING_SQL,
    APPROVAL_BINDING_SQL,
)

pytestmark = pytest.mark.integration

CLI_ARTIFACT_SHA256 = "c" * 64
CLI_VERSION = "1.0.0"
COMPLETE_ROWS = 7


@pytest.fixture
def p0_repository(mysql_engine: Engine, migrated_schema: None) -> Generator[P0CampaignRepository]:
    repository = P0CampaignRepository(mysql_engine)
    yield repository
    with mysql_engine.begin() as connection:
        _delete_p0_evidence(connection)


def test_registration_persists_exact_scope_and_is_idempotent(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()

    first = p0_repository.register(manifest)
    second = p0_repository.register(manifest)

    assert first == second
    assert first.campaign_id == manifest.campaign_id
    assert first.manifest_sha256 == manifest.manifest_sha256
    assert len(first.units) == 14
    assert tuple(unit.ordinal for unit in first.units) == tuple(range(1, 15))
    assert tuple((unit.business_date, unit.institution_id) for unit in first.units) == tuple(
        (unit.batch_identity.business_date, unit.batch_identity.institution_id)
        for unit in manifest.units
    )
    assert all(unit.state is P0EvidenceState.NOT_ATTEMPTED for unit in first.units)
    assert all(not unit.formal_launch_consumed for unit in first.units)
    with mysql_engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM p0_campaign").scalar_one() == 1
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_campaign_unit").scalar_one() == 14
        )


def test_registration_rejects_a_different_valid_manifest_for_same_campaign(
    p0_repository: P0CampaignRepository,
) -> None:
    manifest = build_round3_manifest()
    altered = P0CampaignManifest.create(
        contract_version=manifest.contract_version,
        campaign_id=manifest.campaign_id,
        timezone=manifest.timezone,
        source_timestamp_semantics=manifest.source_timestamp_semantics,
        institutions=manifest.institutions,
        units=manifest.units,
        created_at_utc=manifest.created_at_utc,
        created_by="cardbi.round3.p0.contract.altered",
    )
    p0_repository.register(manifest)

    with pytest.raises(P0CampaignConflictError, match="manifest"):
        p0_repository.register(altered)


def test_registration_rejects_preexisting_evidence_without_an_exact_p0_intent(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    with mysql_engine.begin() as connection:
        _insert_matching_round2_and_input_evidence(connection, manifest)

    with pytest.raises(P0CampaignIntegrityError, match="intent"):
        p0_repository.register(manifest)


@pytest.mark.parametrize(
    "mutation",
    ["duplicate_attempt", "wrong_input_hash", "input_without_package"],
)
def test_registration_rejects_duplicate_or_contradictory_preexisting_evidence(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    mutation: str,
) -> None:
    manifest = build_round3_manifest()
    with mysql_engine.begin() as connection:
        _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            duplicate_attempt=mutation == "duplicate_attempt",
            wrong_input_hash=mutation == "wrong_input_hash",
            omit_package=mutation == "input_without_package",
        )

    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.register(manifest)


def test_source_attachment_rejects_dangling_mismatched_and_replacement_references(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.attach_source_evidence(
            manifest.campaign_id,
            1,
            manifest.manifest_sha256,
            smartbi_unit_id=9_999_999,
            smartbi_attempt_id=None,
            smartbi_package_id=None,
            intent_token=intent.intent_token,
            cli_artifact_sha256=CLI_ARTIFACT_SHA256,
            cli_version=CLI_VERSION,
            managed_binding=BINDING,
            cli_row_count=None,
            cli_total_rows=None,
            parsed_row_count=None,
            manifest_raw_row_count=None,
        )

    with mysql_engine.begin() as connection:
        wrong_unit_id = connection.exec_driver_sql(
            "INSERT INTO smartbi_extraction_unit "
            "(source_resource_id,institution_id,business_date,status,fencing_token,"
            "created_at_utc,updated_at_utc) VALUES "
            "(%s,%s,'2026-08-08','pending',0,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))",
            (
                manifest.units[0].batch_identity.source_resource_id,
                manifest.units[0].batch_identity.institution_id,
            ),
        ).lastrowid
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.attach_source_evidence(
            manifest.campaign_id,
            1,
            manifest.manifest_sha256,
            smartbi_unit_id=int(wrong_unit_id),
            smartbi_attempt_id=None,
            smartbi_package_id=None,
            intent_token=intent.intent_token,
            cli_artifact_sha256=CLI_ARTIFACT_SHA256,
            cli_version=CLI_VERSION,
            managed_binding=BINDING,
            cli_row_count=None,
            cli_total_rows=None,
            parsed_row_count=None,
            manifest_raw_row_count=None,
        )

    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, _input_version_id = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                include_input=False,
                source_run_id=intent.intent_token,
            )
        )
    attached = _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=package_id,
    )
    assert attached.state is P0EvidenceState.RAW_COMPLETE
    assert attached.formal_launch_consumed is True

    with mysql_engine.begin() as connection:
        other_unit_id = connection.exec_driver_sql(
            "INSERT INTO smartbi_extraction_unit "
            "(source_resource_id,institution_id,business_date,status,fencing_token,"
            "created_at_utc,updated_at_utc) VALUES "
            "('other-source','other-institution','2026-08-01','pending',0,"
            "UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
        ).lastrowid
    with pytest.raises(P0CampaignConflictError):
        p0_repository.attach_source_evidence(
            manifest.campaign_id,
            1,
            manifest.manifest_sha256,
            smartbi_unit_id=int(other_unit_id),
            smartbi_attempt_id=None,
            smartbi_package_id=None,
            intent_token=intent.intent_token,
            cli_artifact_sha256=CLI_ARTIFACT_SHA256,
            cli_version=CLI_VERSION,
            managed_binding=BINDING,
            cli_row_count=None,
            cli_total_rows=None,
            parsed_row_count=None,
            manifest_raw_row_count=None,
        )


def test_input_attachment_requires_exact_committed_lineage(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, input_version_id = (
            _insert_matching_round2_and_input_evidence(
                connection, manifest, source_run_id=intent.intent_token
            )
        )
    assert input_version_id is not None
    _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=package_id,
    )

    attached = p0_repository.attach_input_evidence(
        manifest.campaign_id,
        1,
        manifest.manifest_sha256,
        input_version_id.hex(),
    )

    assert attached.state is P0EvidenceState.INPUT_COMMITTED
    assert attached.control_state == "complete"
    assert (
        p0_repository.attach_input_evidence(
            manifest.campaign_id,
            1,
            manifest.manifest_sha256,
            input_version_id.hex(),
        )
        == attached
    )
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.attach_input_evidence(
            manifest.campaign_id,
            2,
            manifest.manifest_sha256,
            input_version_id.hex(),
        )


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ({"intent_token": "d" * 64}, "intent"),
        ({"cli_artifact_sha256": "d" * 64}, "CLI"),
        ({"cli_version": "9.9.9"}, "CLI"),
        ({"cli_total_rows": COMPLETE_ROWS + 1}, "completeness"),
        ({"parsed_row_count": COMPLETE_ROWS - 1}, "completeness"),
        ({"manifest_raw_row_count": COMPLETE_ROWS + 1}, "completeness"),
    ],
)
def test_source_attachment_requires_exact_intent_cli_and_completeness_evidence(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    mutation: dict[str, str | int],
    expected: str,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, _ = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                include_input=False,
                source_run_id=intent.intent_token,
            )
        )
    arguments: dict[str, Any] = {
        "intent_token": intent.intent_token,
        "smartbi_unit_id": source_unit_id,
        "smartbi_attempt_id": source_attempt_id,
        "smartbi_package_id": package_id,
        "cli_artifact_sha256": CLI_ARTIFACT_SHA256,
        "cli_version": CLI_VERSION,
        "cli_row_count": COMPLETE_ROWS,
        "cli_total_rows": COMPLETE_ROWS,
        "parsed_row_count": COMPLETE_ROWS,
        "manifest_raw_row_count": COMPLETE_ROWS,
        "managed_binding": BINDING,
    }
    arguments.update(mutation)

    with pytest.raises(P0CampaignIntegrityError, match=expected):
        p0_repository.attach_source_evidence(
            manifest.campaign_id,
            1,
            manifest.manifest_sha256,
            **arguments,
        )


def test_database_procedures_reject_replace_and_erase_of_attached_evidence(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, input_version_id = (
            _insert_matching_round2_and_input_evidence(
                connection, manifest, source_run_id=intent.intent_token
            )
        )
    assert package_id is not None
    assert input_version_id is not None
    _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=package_id,
    )
    p0_repository.attach_input_evidence(
        manifest.campaign_id,
        1,
        manifest.manifest_sha256,
        input_version_id.hex(),
    )

    calls = (
        (
            "CALL attach_p0_source_evidence(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
            + BINDING_SQL
            + ",%s)",
            (
                manifest.campaign_id,
                1,
                manifest.manifest_sha256,
                intent.intent_token,
                source_unit_id,
                source_attempt_id,
                package_id + 1,
                CLI_ARTIFACT_SHA256,
                CLI_VERSION,
                COMPLETE_ROWS,
                COMPLETE_ROWS,
                COMPLETE_ROWS,
                COMPLETE_ROWS,
                datetime(2026, 10, 8, 1),
            ),
        ),
        (
            "CALL attach_p0_source_evidence(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
            + BINDING_SQL
            + ",%s)",
            (
                manifest.campaign_id,
                1,
                manifest.manifest_sha256,
                "d" * 64,
                source_unit_id,
                source_attempt_id,
                package_id,
                CLI_ARTIFACT_SHA256,
                CLI_VERSION,
                COMPLETE_ROWS,
                COMPLETE_ROWS,
                COMPLETE_ROWS,
                COMPLETE_ROWS,
                datetime(2026, 10, 8, 1),
            ),
        ),
        (
            "CALL attach_p0_input_evidence(%s,%s,%s,%s,%s)",
            (
                manifest.campaign_id,
                1,
                manifest.manifest_sha256,
                "e" * 64,
                datetime(2026, 10, 8, 1),
            ),
        ),
    )
    for statement, parameters in calls:
        with mysql_engine.connect() as connection:
            with pytest.raises(DBAPIError):
                connection.exec_driver_sql(statement, parameters)
            connection.rollback()

    unit = p0_repository.inspect(manifest.campaign_id).units[0]  # type: ignore[union-attr]
    assert unit.formal_launch_consumed is True
    assert unit.smartbi_unit_id == source_unit_id
    assert unit.smartbi_attempt_id == source_attempt_id
    assert unit.smartbi_package_id == package_id
    assert unit.input_version_id == input_version_id.hex()


def test_create_intent_is_exact_and_idempotent(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    first = _create_intent(p0_repository, manifest)
    second = _create_intent(p0_repository, manifest)

    assert first == second
    assert first.ordinal == 1
    assert first.source_resource_id == manifest.units[0].batch_identity.source_resource_id
    assert first.source_alias == manifest.units[0].source_alias
    assert first.institution_id == manifest.units[0].batch_identity.institution_id
    assert first.business_date == manifest.units[0].batch_identity.business_date
    assert first.source_start_date == first.business_date
    assert first.source_end_date == first.business_date
    assert first.source_limit is None
    assert first.cli_artifact_sha256 == CLI_ARTIFACT_SHA256
    assert first.cli_version == CLI_VERSION
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.create_intent(
            manifest.campaign_id,
            manifest.manifest_sha256,
            cli_artifact_sha256="d" * 64,
            cli_version=CLI_VERSION,
            managed_binding=BINDING,
        )
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 1
        )


def test_concurrent_intent_creation_serializes_to_one_durable_token(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    manifest = build_round3_manifest()
    repository = P0CampaignRepository(mysql_engine)
    repository.register(manifest)
    _record_initial_approval(repository, manifest)
    barrier = Barrier(2)

    def create() -> str:
        barrier.wait(timeout=5)
        return (
            P0CampaignRepository(mysql_engine)
            .create_intent(
                manifest.campaign_id,
                manifest.manifest_sha256,
                cli_artifact_sha256=CLI_ARTIFACT_SHA256,
                cli_version=CLI_VERSION,
                managed_binding=BINDING,
            )
            .intent_token
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = tuple(pool.map(lambda _value: create(), range(2)))
        assert tokens[0] == tokens[1]
        with mysql_engine.connect() as connection:
            assert (
                connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one()
                == 1
            )
    finally:
        with mysql_engine.begin() as connection:
            _delete_p0_evidence(connection)


def test_round2_attempt_and_p0_intent_race_has_exactly_one_launch_authority(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    manifest = build_round3_manifest()
    repository = P0CampaignRepository(mysql_engine)
    repository.register(manifest)
    _record_initial_approval(repository, manifest)
    unit = manifest.units[0]
    identity = UnitIdentity(
        unit.batch_identity.source_resource_id,
        unit.batch_identity.institution_id,
        unit.batch_identity.business_date,
    )
    round2 = _ExtractionLedgerRepository(
        mysql_engine,
        initial_checkpoint_date=date(2026, 7, 31),
    )
    lease = round2.acquire_unit(
        identity,
        "round2-race-worker",
        timedelta(minutes=5),
        datetime(2026, 10, 8, tzinfo=timezone.utc),
    )
    assert lease is not None
    p0_called = Event()
    attempt_called = Event()

    def rendezvous(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if statement.startswith("CALL create_p0_execution_intent"):
            p0_called.set()

    def create_intent() -> str:
        try:
            _create_intent(P0CampaignRepository(mysql_engine), manifest)
            return "p0"
        except P0CampaignStoppedError:
            return "round2"

    def create_attempt() -> str:
        attempt_called.set()
        try:
            round2.start_attempt(
                lease,
                AttemptIdentity(
                    "round2-race-attempt",
                    "round2-unrelated-run",
                    1,
                    1,
                    AttemptKind.SOURCE,
                ),
                datetime(2026, 10, 8, 0, 1, tzinfo=timezone.utc),
            )
            return "round2"
        except PackageConflictError:
            return "p0"

    blocker = mysql_engine.connect()
    blocker_transaction = blocker.begin()
    blocker.execute(
        text(
            "SELECT unit_id FROM smartbi_extraction_unit "
            "WHERE source_resource_id=:source AND institution_id=:institution "
            "AND business_date=:business_date FOR UPDATE"
        ),
        {
            "source": identity.source_resource_id,
            "institution": identity.institution_id,
            "business_date": identity.business_date,
        },
    ).one()
    listener_installed = False
    try:
        event.listen(mysql_engine, "before_cursor_execute", rendezvous)
        listener_installed = True
        with ThreadPoolExecutor(max_workers=2) as pool:
            intent_future = pool.submit(create_intent)
            assert p0_called.wait(timeout=10)
            try:
                early_intent_outcome = intent_future.result(timeout=0.5)
            except TimeoutError:
                early_intent_outcome = None
            attempt_future = pool.submit(create_attempt)
            assert attempt_called.wait(timeout=10)
            blocker_transaction.commit()
            outcomes = (
                early_intent_outcome or intent_future.result(timeout=10),
                attempt_future.result(timeout=10),
            )

        with mysql_engine.connect() as connection:
            counts = (
                int(
                    connection.exec_driver_sql(
                        "SELECT COUNT(*) FROM p0_execution_intent"
                    ).scalar_one()
                ),
                int(
                    connection.exec_driver_sql(
                        "SELECT COUNT(*) FROM smartbi_extraction_attempt"
                    ).scalar_one()
                ),
            )
        assert outcomes in {("p0", "p0"), ("round2", "round2")}
        assert counts in {(1, 0), (0, 1)}
    finally:
        if blocker_transaction.is_active:
            blocker_transaction.rollback()
        blocker.close()
        if listener_installed:
            event.remove(mysql_engine, "before_cursor_execute", rendezvous)
        with mysql_engine.begin() as connection:
            _delete_p0_evidence(connection)


@pytest.mark.parametrize("cut", ["attempt", "package", "input"])
def test_post_intent_recensus_allows_only_exact_null_to_value_recovery(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    cut: str,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, input_version_id = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                source_run_id=intent.intent_token,
                omit_package=cut == "attempt",
                include_input=cut == "input",
            )
        )

    with pytest.raises(P0CampaignStoppedError):
        _create_intent(p0_repository, manifest)

    recensused = p0_repository.inspect(manifest.campaign_id)
    assert recensused is not None
    assert recensused.units[0].smartbi_unit_id == source_unit_id
    assert recensused.units[0].smartbi_attempt_id == source_attempt_id
    assert recensused.units[0].smartbi_package_id is None
    attached = _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=package_id,
    )
    assert attached.state is (
        P0EvidenceState.RAW_COMPLETE if package_id is not None else P0EvidenceState.SOURCE_ATTEMPTED
    )
    if cut == "input":
        assert input_version_id is not None
        attached = p0_repository.attach_input_evidence(
            manifest.campaign_id,
            1,
            manifest.manifest_sha256,
            input_version_id.hex(),
        )
        assert attached.state is P0EvidenceState.INPUT_COMMITTED


@pytest.mark.parametrize("mutation", ["run_mismatch", "multiple_attempts", "unknown_effect"])
def test_post_intent_recensus_consumes_but_never_adopts_unsafe_attempts(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    mutation: str,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, _, _ = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            source_run_id=(
                "mismatched-source-run" if mutation == "run_mismatch" else intent.intent_token
            ),
            duplicate_attempt=mutation == "multiple_attempts",
            omit_package=True,
            include_input=False,
        )
        if mutation == "unknown_effect":
            connection.execute(
                text(
                    "UPDATE smartbi_extraction_attempt SET source_effect_state='unknown',"
                    "source_effect_unknown_at_utc=:now,source_effect_stopped_at_utc=NULL "
                    "WHERE attempt_id=:attempt"
                ),
                {
                    "now": datetime(2026, 10, 8, 0, 31),
                    "attempt": source_attempt_id,
                },
            )

    with pytest.raises(P0CampaignStoppedError):
        _create_intent(p0_repository, manifest)

    evidence = p0_repository.inspect(manifest.campaign_id)
    assert evidence is not None
    unit = evidence.units[0]
    assert unit.control_state == "halted"
    assert unit.formal_launch_consumed is True
    assert unit.smartbi_unit_id == source_unit_id
    assert unit.smartbi_attempt_id == source_attempt_id
    assert unit.intent_token is None
    with pytest.raises(P0CampaignIntegrityError):
        _attach_exact_source(
            p0_repository,
            manifest,
            intent.intent_token,
            smartbi_unit_id=source_unit_id,
            smartbi_attempt_id=source_attempt_id,
            smartbi_package_id=None,
        )


def test_direct_source_attachment_cannot_forge_equal_package_counts(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, _ = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                source_run_id=intent.intent_token,
                include_input=False,
            )
        )
    assert package_id is not None

    with mysql_engine.connect() as connection:
        with pytest.raises(DBAPIError):
            connection.exec_driver_sql(
                "CALL attach_p0_source_evidence(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                + BINDING_SQL
                + ",%s)",
                (
                    manifest.campaign_id,
                    1,
                    manifest.manifest_sha256,
                    intent.intent_token,
                    source_unit_id,
                    source_attempt_id,
                    package_id,
                    CLI_ARTIFACT_SHA256,
                    CLI_VERSION,
                    COMPLETE_ROWS + 1,
                    COMPLETE_ROWS + 1,
                    COMPLETE_ROWS + 1,
                    COMPLETE_ROWS + 1,
                    datetime(2026, 10, 8, 1),
                ),
            )
        connection.rollback()

    evidence = p0_repository.inspect(manifest.campaign_id)
    assert evidence is not None
    unit_evidence = evidence.units[0]
    assert unit_evidence.smartbi_package_id is None
    assert unit_evidence.cli_row_count is None


def test_legacy_package_without_verified_counts_is_ineligible_for_formal_attachment(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, _ = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                source_run_id=intent.intent_token,
                include_input=False,
                package_count=None,
            )
        )
    assert package_id is not None

    with pytest.raises(P0CampaignIntegrityError, match="completeness"):
        _attach_exact_source(
            p0_repository,
            manifest,
            intent.intent_token,
            smartbi_unit_id=source_unit_id,
            smartbi_attempt_id=source_attempt_id,
            smartbi_package_id=package_id,
        )


def test_elapsed_time_never_reopens_or_replaces_an_execution_intent(
    mysql_engine: Engine,
    migrated_schema: None,
) -> None:
    manifest = build_round3_manifest()
    early = P0CampaignRepository(
        mysql_engine,
        clock=lambda: datetime(2026, 10, 8, tzinfo=timezone.utc),
    )
    early.register(manifest)
    first = _create_intent(
        early,
        manifest,
        approved_at=datetime(2026, 10, 7, 23, 59, 59, tzinfo=timezone.utc),
    )

    late = P0CampaignRepository(
        mysql_engine,
        clock=lambda: datetime(2036, 10, 8, tzinfo=timezone.utc),
    )
    try:
        recovered = _create_intent(late, manifest)
        assert recovered == first
        assert late.inspect_intent(first.intent_token) == first
    finally:
        with mysql_engine.begin() as connection:
            _delete_p0_evidence(connection)


def test_completed_unit_intent_does_not_block_the_next_unit(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    first = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, input_version_id = (
            _insert_matching_round2_and_input_evidence(
                connection, manifest, source_run_id=first.intent_token
            )
        )
    assert package_id is not None
    assert input_version_id is not None
    _attach_exact_source(
        p0_repository,
        manifest,
        first.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=package_id,
    )
    p0_repository.attach_input_evidence(
        manifest.campaign_id,
        1,
        manifest.manifest_sha256,
        input_version_id.hex(),
    )

    second = _create_intent(p0_repository, manifest)

    assert first.ordinal == 1
    assert second.ordinal == 2
    assert second.intent_token != first.intent_token


def test_halted_prior_unit_blocks_a_later_intent_even_after_time_passes(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    with mysql_engine.begin() as connection:
        _insert_matching_round2_and_input_evidence(
            connection, manifest, include_input=False, omit_package=True
        )

    with pytest.raises(P0CampaignStoppedError):
        _create_intent(p0_repository, manifest)

    campaign = p0_repository.inspect(manifest.campaign_id)
    assert campaign is not None
    assert campaign.units[0].state is P0EvidenceState.SOURCE_ATTEMPTED
    assert campaign.units[0].formal_launch_consumed is True
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 0
        )


@pytest.mark.parametrize("approval_offset,decision_offset", [(-1, 1), (0, 1), (1, 0)])
def test_continuation_rejects_approval_before_halt_or_after_decision(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    approval_offset: int,
    decision_offset: int,
) -> None:
    """Readiness predating durable halt or postdating the decision cannot renew it."""
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        unit_id, attempt_id, _, _ = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            include_input=False,
            omit_package=True,
            source_run_id=intent.intent_token,
        )
    _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=unit_id,
        smartbi_attempt_id=attempt_id,
        smartbi_package_id=None,
    )
    with mysql_engine.begin() as connection:
        halted = connection.exec_driver_sql(
            "SELECT updated_at_utc FROM p0_campaign_unit WHERE ordinal=1"
        ).scalar_one()
        connection.exec_driver_sql(
            "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
            + APPROVAL_BINDING_SQL
            + ",%s,%s)",
            (
                "8" * 64,
                manifest.campaign_id,
                manifest.manifest_sha256,
                "9" * 64,
                "a" * 64,
                "ops.user@example.internal",
                halted + timedelta(microseconds=approval_offset),
            ),
        ).close()
    decision = P0ContinuationDecision(
        continuation_token="4" * 64,
        approval_token="8" * 64,
        campaign_id=manifest.campaign_id,
        manifest_sha256=manifest.manifest_sha256,
        affected_ordinal=1,
        target_ordinal=2,
        actor="ops.user@example.internal",
        classified_cause="incomplete_extraction",
        evidence_sha256="5" * 64,
        scope_assessment="unit_local",
        renewed_readiness_sha256="a" * 64,
        created_at_utc=(halted + timedelta(microseconds=decision_offset)).replace(
            tzinfo=timezone.utc
        ),
    )
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.record_continuation(decision)
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_continuation_audit").scalar_one()
            == 0
        )


def test_continuation_is_append_only_and_targets_only_a_later_unattempted_unit(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, _package_id, _input_id = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                include_input=False,
                omit_package=True,
                source_run_id=intent.intent_token,
            )
        )
    _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=None,
    )
    approval = (
        "8" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "9" * 64,
        "a" * 64,
        "ops.user@example.internal",
        _database_now(mysql_engine),
    )
    with mysql_engine.begin() as connection:
        for _attempt in range(2):
            connection.exec_driver_sql(
                "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                + APPROVAL_BINDING_SQL
                + ",%s,%s)",
                approval,
            ).close()
    with mysql_engine.connect() as connection:
        with pytest.raises(DBAPIError):
            connection.exec_driver_sql(
                "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                + APPROVAL_BINDING_SQL
                + ",%s,%s)",
                (*approval[:-2], "different.operator@example.internal", approval[-1]),
            )
        connection.rollback()
    decision = P0ContinuationDecision(
        continuation_token="4" * 64,
        approval_token=approval[0],
        campaign_id=manifest.campaign_id,
        manifest_sha256=manifest.manifest_sha256,
        affected_ordinal=1,
        target_ordinal=2,
        actor="ops.user@example.internal",
        classified_cause="incomplete_extraction",
        evidence_sha256="5" * 64,
        scope_assessment="unit_local",
        renewed_readiness_sha256="a" * 64,
        created_at_utc=approval[-1].replace(tzinfo=timezone.utc),
    )

    assert p0_repository.record_continuation(decision) == decision
    assert p0_repository.record_continuation(decision) == decision
    with pytest.raises(P0CampaignConflictError):
        p0_repository.record_continuation(
            replace(decision, actor="different.operator@example.internal")
        )
    with pytest.raises(P0CampaignConflictError):
        p0_repository.record_continuation(replace(decision, approval_token="e" * 64))
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.record_continuation(
            replace(decision, continuation_token="7" * 64, target_ordinal=3)
        )
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT LOWER(HEX(approval_token)) FROM p0_continuation_audit "
                "WHERE continuation_token=UNHEX(%s)",
                (decision.continuation_token,),
            ).scalar_one()
            == approval[0]
        )
        with pytest.raises(DBAPIError):
            connection.exec_driver_sql(
                "CALL record_p0_continuation(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    decision.continuation_token,
                    decision.campaign_id,
                    decision.manifest_sha256,
                    decision.affected_ordinal,
                    decision.target_ordinal,
                    "different.operator@example.internal",
                    decision.classified_cause,
                    decision.evidence_sha256,
                    decision.scope_assessment,
                    decision.renewed_readiness_sha256,
                    decision.approval_token,
                    decision.created_at_utc.replace(tzinfo=None),
                ),
            )
        connection.rollback()
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_continuation_audit").scalar_one()
            == 1
        )
        report = (
            connection.exec_driver_sql(
                "CALL inspect_p0_campaign_report(%s,%s)",
                (manifest.campaign_id, manifest.manifest_sha256),
            )
            .mappings()
            .one()
        )
        assert int(report["unit_count"]) == 14
        assert int(report["halted_count"]) == 1
        assert int(report["continuation_count"]) == 1
        status = (
            connection.exec_driver_sql(
                "CALL inspect_p0_campaign_status(%s,%s)",
                (manifest.campaign_id, manifest.manifest_sha256),
            )
            .mappings()
            .all()
        )
        assert len(status) == 14
        first = status[0]
        assert first["source_effect"] == "attempted"
        assert first["raw_state"] == "absent"
        assert first["input_state"] == "absent"
        assert first["derived_state"] == "source_attempted"
        assert int(first["source_attempt_count"]) == 1
        assert int(first["contained_child_launch_count"]) == 0
        assert first["run_identity"] == intent.intent_token
        assert first["cli_artifact_sha256"] == intent.cli_artifact_sha256
        assert first["cli_version"] == intent.cli_version
        assert first["raw_identity"] is None
        assert first["input_identity"] is None
    next_intent = _create_intent(p0_repository, manifest)
    assert next_intent.ordinal == 2
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.record_continuation(
            replace(decision, continuation_token="b" * 64, target_ordinal=1)
        )


@pytest.mark.parametrize("newer_readiness", ["c" * 64, "3" * 64, None])
def test_continuation_requires_current_renewed_readiness_and_exact_next_target(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    newer_readiness: str | None,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, _package_id, _input_id = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                include_input=False,
                omit_package=True,
                source_run_id=intent.intent_token,
            )
        )
    _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=None,
    )
    approval = (
        "1" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "2" * 64,
        "3" * 64,
        "ops.user@example.internal",
        _database_now(mysql_engine),
    )
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
            + APPROVAL_BINDING_SQL
            + ",%s,%s)",
            approval,
        ).close()

    base = P0ContinuationDecision(
        continuation_token="4" * 64,
        approval_token=approval[0],
        campaign_id=manifest.campaign_id,
        manifest_sha256=manifest.manifest_sha256,
        affected_ordinal=1,
        target_ordinal=2,
        actor="ops.user@example.internal",
        classified_cause="incomplete_extraction",
        evidence_sha256="5" * 64,
        scope_assessment="unit_local",
        renewed_readiness_sha256="3" * 64,
        created_at_utc=_database_now(mysql_engine).replace(tzinfo=timezone.utc),
    )
    for invalid in (
        replace(base, continuation_token="6" * 64, target_ordinal=3),
        replace(base, continuation_token="7" * 64, renewed_readiness_sha256="8" * 64),
        replace(base, continuation_token="9" * 64, scope_assessment="campaign_wide"),
    ):
        with pytest.raises(P0CampaignIntegrityError):
            p0_repository.record_continuation(invalid)

    assert p0_repository.record_continuation(base) == base
    newer_approval = (
        "a" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "b" * 64,
        newer_readiness,
        "ops.user@example.internal",
        _database_now(mysql_engine),
    )
    with mysql_engine.connect() as snapshot_connection:
        # Force an old REPEATABLE READ snapshot before the new approval commits.
        snapshot_connection.exec_driver_sql("SELECT COUNT(*) FROM p0_managed_node_approval")
        with mysql_engine.begin() as connection:
            if newer_readiness is None:
                connection.exec_driver_sql(
                    "UPDATE p0_campaign_unit SET updated_at_utc=UTC_TIMESTAMP(6) WHERE ordinal=1"
                )
            else:
                connection.exec_driver_sql(
                    "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                    + APPROVAL_BINDING_SQL
                    + ",%s,%s)",
                    newer_approval,
                ).close()
        outcome = (
            snapshot_connection.exec_driver_sql(
                "CALL create_p0_execution_intent(%s,%s,%s,%s,%s,%s," + BINDING_SQL + ",%s)",
                (
                    "d" * 64,
                    manifest.campaign_id,
                    2,
                    manifest.manifest_sha256,
                    CLI_ARTIFACT_SHA256,
                    CLI_VERSION,
                    _database_now(mysql_engine),
                ),
            )
            .mappings()
            .one()
        )
        assert outcome["outcome"] == "stopped"
        snapshot_connection.rollback()
    with pytest.raises(P0CampaignStoppedError):
        _create_intent(p0_repository, manifest)


@pytest.mark.parametrize("reference", ["superseded", "equal_digest_distinct", "missing"])
def test_continuation_rejects_superseded_or_missing_exact_approval(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
    reference: str,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        unit_id, attempt_id, _, _ = _insert_matching_round2_and_input_evidence(
            connection,
            manifest,
            include_input=False,
            omit_package=True,
            source_run_id=intent.intent_token,
        )
    _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=unit_id,
        smartbi_attempt_id=attempt_id,
        smartbi_package_id=None,
    )
    actor = "ops.user@example.internal"
    for token, attestation, readiness in (
        ("1" * 64, "2" * 64, "3" * 64),
        ("4" * 64, "5" * 64, "3" * 64 if reference == "equal_digest_distinct" else "6" * 64),
    ):
        with mysql_engine.begin() as connection:
            connection.exec_driver_sql(
                "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                + APPROVAL_BINDING_SQL
                + ",%s,%s)",
                (
                    token,
                    manifest.campaign_id,
                    manifest.manifest_sha256,
                    attestation,
                    readiness,
                    actor,
                    _database_now(mysql_engine),
                ),
            ).close()
    decision = P0ContinuationDecision(
        continuation_token="7" * 64,
        approval_token="8" * 64 if reference == "missing" else "1" * 64,
        campaign_id=manifest.campaign_id,
        manifest_sha256=manifest.manifest_sha256,
        affected_ordinal=1,
        target_ordinal=2,
        actor=actor,
        classified_cause="incomplete_extraction",
        evidence_sha256="9" * 64,
        scope_assessment="unit_local",
        renewed_readiness_sha256="3" * 64,
        created_at_utc=_database_now(mysql_engine).replace(tzinfo=timezone.utc),
    )
    with pytest.raises(P0CampaignIntegrityError):
        p0_repository.record_continuation(decision)
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_continuation_audit").scalar_one()
            == 0
        )
    with pytest.raises(P0CampaignStoppedError):
        _create_intent(p0_repository, manifest)


def test_approval_and_continuation_concurrent_exact_retries_are_idempotent(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    manifest = build_round3_manifest()
    p0_repository.register(manifest)
    intent = _create_intent(p0_repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, _package_id, _input_id = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                include_input=False,
                omit_package=True,
                source_run_id=intent.intent_token,
            )
        )
    _attach_exact_source(
        p0_repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=None,
    )
    approval = (
        "d" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "e" * 64,
        "f" * 64,
        "ops.user@example.internal",
        _database_now(mysql_engine),
    )

    def concurrent_call(sql: str, parameters: tuple[Any, ...]) -> BaseException | None:
        barrier.wait()
        try:
            with mysql_engine.begin() as connection:
                connection.exec_driver_sql(sql, parameters).close()
        except BaseException as error:  # captured so both workers always join
            return error
        return None

    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(
            pool.map(
                lambda _: concurrent_call(
                    "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                    + APPROVAL_BINDING_SQL
                    + ",%s,%s)",
                    approval,
                ),
                range(2),
            )
        )
    assert outcomes == (None, None)

    conflicting_approval = (
        "a" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "b" * 64,
        "f" * 64,
        "ops.user@example.internal",
        datetime(2026, 10, 8, 0, 44),
    )
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(
            pool.map(
                lambda actor: concurrent_call(
                    "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                    + APPROVAL_BINDING_SQL
                    + ",%s,%s)",
                    (*conflicting_approval[:-2], actor, conflicting_approval[-1]),
                ),
                ("ops.user@example.internal", "different.operator@example.internal"),
            )
        )
    assert sum(outcome is None for outcome in outcomes) == 1
    assert sum(isinstance(outcome, DBAPIError) for outcome in outcomes) == 1

    decision = P0ContinuationDecision(
        continuation_token="1" * 64,
        approval_token=approval[0],
        campaign_id=manifest.campaign_id,
        manifest_sha256=manifest.manifest_sha256,
        affected_ordinal=1,
        target_ordinal=2,
        actor="ops.user@example.internal",
        classified_cause="incomplete_extraction",
        evidence_sha256="2" * 64,
        scope_assessment="unit_local",
        renewed_readiness_sha256="f" * 64,
        created_at_utc=_database_now(mysql_engine).replace(tzinfo=timezone.utc),
    )
    continuation = (
        decision.continuation_token,
        decision.campaign_id,
        decision.manifest_sha256,
        decision.affected_ordinal,
        decision.target_ordinal,
        decision.actor,
        decision.classified_cause,
        decision.evidence_sha256,
        decision.scope_assessment,
        decision.renewed_readiness_sha256,
        decision.approval_token,
        decision.created_at_utc.replace(tzinfo=None),
    )
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(
            pool.map(
                lambda _: concurrent_call(
                    "CALL record_p0_continuation(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    continuation,
                ),
                range(2),
            )
        )
    assert outcomes == (None, None)
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(
            pool.map(
                lambda actor: concurrent_call(
                    "CALL record_p0_continuation(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (*continuation[:5], actor, *continuation[6:]),
                ),
                (decision.actor, "different.operator@example.internal"),
            )
        )
    assert sum(outcome is None for outcome in outcomes) == 1
    assert sum(isinstance(outcome, DBAPIError) for outcome in outcomes) == 1
    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM p0_managed_node_approval WHERE approval_token=UNHEX(%s)",
                (approval[0],),
            ).scalar_one()
            == 1
        )
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM p0_continuation_audit WHERE continuation_token=UNHEX(%s)",
                (decision.continuation_token,),
            ).scalar_one()
            == 1
        )


def test_p0_routines_use_the_isolated_test_definer(
    p0_repository: P0CampaignRepository,
    mysql_engine: Engine,
) -> None:
    del p0_repository
    expected = {
        "assert_p0_downgrade_safe",
        "reconcile_p0_runtime_source",
        "authorize_p0_dispatch",
        "validate_p0_affected_chains_read_view",
        "validate_p0_current_authorization_read_view",
        "reconcile_p0_registration_evidence",
        "evaluate_p0_execution_intent",
        "recover_p0_execution_intent",
        "lock_p0_authorization_scope",
        "validate_p0_affected_chains",
        "validate_p0_current_authorization",
        "validate_p0_source_start",
        "inspect_p0_continuation_decision",
        "create_p0_execution_intent",
        "attach_p0_source_evidence",
        "attach_p0_input_evidence",
        "record_p0_managed_node_approval",
        "record_p0_continuation",
        "inspect_p0_readiness",
        "inspect_p0_readiness_definition",
        "inspect_p0_campaign_status",
        "inspect_p0_campaign_report",
        "rebind_p0_execution_intent",
        "inspect_p0_rebound_intent",
    }
    with mysql_engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT ROUTINE_NAME,DEFINER,SECURITY_TYPE FROM information_schema.ROUTINES "
            "WHERE ROUTINE_SCHEMA='cardbi_test' AND ROUTINE_NAME LIKE '%%p0%%'"
        ).all()
    assert {row[0] for row in rows} == expected
    assert {(row[1], row[2]) for row in rows} == {("cardbi_test@%", "DEFINER")}


@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
def test_every_p0_mutation_recovers_exactly_across_commit_loss(
    mysql_engine: Engine,
    migrated_schema: None,
    boundary: str,
) -> None:
    for mutation in ("register", "intent", "source", "input", "continuation"):
        manifest = build_round3_manifest()
        base = P0CampaignRepository(mysql_engine, token_factory=lambda: "d" * 64)
        try:
            context = _prepare_recovery_mutation(mysql_engine, base, manifest, mutation)
            fault_engine = _commit_loss_engine(mysql_engine, boundary)
            try:
                recovered = context["invoke"](
                    P0CampaignRepository(
                        fault_engine,
                        token_factory=lambda: "d" * 64,
                        retry_backoff_seconds=0,
                        sleeper=lambda _seconds: None,
                    )
                )
            finally:
                fault_engine.dispose()
            context["assert_exact"](recovered)
        finally:
            with mysql_engine.begin() as connection:
                _delete_p0_evidence(connection)


@pytest.mark.parametrize("error_number", [1213, 1205])
def test_deadlock_and_lock_timeout_rollback_whole_transaction_before_bounded_retry(
    mysql_engine: Engine,
    migrated_schema: None,
    monkeypatch: pytest.MonkeyPatch,
    error_number: int,
) -> None:
    manifest = build_round3_manifest()
    original = mysql_engine.dialect.do_execute
    injected = False
    attempts = 0
    rollback_observations: list[tuple[int, int]] = []

    def fail_after_first_unit_insert(cursor, statement, parameters, context):
        nonlocal injected, attempts
        original(cursor, statement, parameters, context)
        if statement.startswith("INSERT INTO p0_campaign_unit") and parameters["ordinal"] == 1:
            attempts += 1
            if not injected:
                injected = True
                raise PyMySqlOperationalError(error_number, "synthetic transient failure")

    def observe_rollback(_seconds: float) -> None:
        with mysql_engine.connect() as connection:
            rollback_observations.append(
                (
                    int(
                        connection.exec_driver_sql("SELECT COUNT(*) FROM p0_campaign").scalar_one()
                    ),
                    int(
                        connection.exec_driver_sql(
                            "SELECT COUNT(*) FROM p0_campaign_unit"
                        ).scalar_one()
                    ),
                )
            )

    monkeypatch.setattr(mysql_engine.dialect, "do_execute", fail_after_first_unit_insert)
    try:
        evidence = P0CampaignRepository(
            mysql_engine,
            max_attempts=2,
            retry_backoff_seconds=0,
            sleeper=observe_rollback,
        ).register(manifest)

        assert injected is True
        assert attempts == 2
        assert rollback_observations == [(0, 0)]
        assert evidence.manifest_sha256 == manifest.manifest_sha256
        assert tuple(unit.ordinal for unit in evidence.units) == tuple(range(1, 15))
    finally:
        with mysql_engine.begin() as connection:
            _delete_p0_evidence(connection)


def test_transient_retry_is_bounded_and_leaves_no_partial_registration(
    mysql_engine: Engine,
    migrated_schema: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = build_round3_manifest()
    original = mysql_engine.dialect.do_execute
    attempts = 0
    sleeps: list[float] = []

    def always_deadlock_after_insert(cursor, statement, parameters, context):
        nonlocal attempts
        original(cursor, statement, parameters, context)
        if statement.startswith("INSERT INTO p0_campaign_unit"):
            attempts += 1
            raise PyMySqlOperationalError(1213, "synthetic persistent deadlock")

    monkeypatch.setattr(mysql_engine.dialect, "do_execute", always_deadlock_after_insert)
    with pytest.raises(P0CampaignIntegrityError, match="deadlock"):
        P0CampaignRepository(
            mysql_engine,
            max_attempts=2,
            retry_backoff_seconds=0.25,
            sleeper=sleeps.append,
        ).register(manifest)

    assert attempts == 2
    assert sleeps == [0.25]
    with mysql_engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM p0_campaign").scalar_one() == 0
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM p0_campaign_unit").scalar_one() == 0


@pytest.mark.parametrize("mutation", ["register", "intent", "source", "input", "continuation"])
def test_unknown_commit_recovery_rejects_a_contradictory_durable_tuple(
    mysql_engine: Engine,
    migrated_schema: None,
    mutation: str,
) -> None:
    manifest = build_round3_manifest()
    base = P0CampaignRepository(mysql_engine, token_factory=lambda: "d" * 64)
    context = _prepare_recovery_mutation(mysql_engine, base, manifest, mutation)

    def contradict() -> None:
        with mysql_engine.begin() as connection:
            if mutation == "register":
                connection.exec_driver_sql(
                    "UPDATE p0_campaign_unit SET source_alias='contradictory.alias' "
                    "WHERE campaign_id=%s AND ordinal=1",
                    (manifest.campaign_id,),
                )
            elif mutation == "intent":
                connection.exec_driver_sql(
                    "UPDATE p0_execution_intent SET ordinal=2 WHERE intent_token=UNHEX(%s)",
                    ("d" * 64,),
                )
            elif mutation == "source":
                connection.exec_driver_sql(
                    "UPDATE p0_campaign_unit SET source_alias='contradictory.alias' "
                    "WHERE campaign_id=%s AND ordinal=1",
                    (manifest.campaign_id,),
                )
            elif mutation == "input":
                connection.exec_driver_sql(
                    "UPDATE input_version SET raw_sha256=%s WHERE input_version_id=%s",
                    (b"z" * 32, context["input_version_id"]),
                )
            else:
                connection.exec_driver_sql(
                    "UPDATE p0_continuation_audit SET actor='other.operator' "
                    "WHERE continuation_token=UNHEX(%s)",
                    ("f" * 64,),
                )

    fault_engine = _commit_loss_engine(mysql_engine, "after_commit", contradict)
    try:
        with pytest.raises((P0CampaignConflictError, P0CampaignIntegrityError)):
            context["invoke"](
                P0CampaignRepository(
                    fault_engine,
                    token_factory=lambda: "d" * 64,
                    retry_backoff_seconds=0,
                    sleeper=lambda _seconds: None,
                )
            )
    finally:
        fault_engine.dispose()
        with mysql_engine.begin() as connection:
            _delete_p0_evidence(connection)


def _prepare_recovery_mutation(
    mysql_engine: Engine,
    repository: P0CampaignRepository,
    manifest: P0CampaignManifest,
    mutation: str,
) -> dict[str, Any]:
    if mutation == "register":

        def assert_registration(value: P0CampaignEvidence) -> None:
            assert value.manifest_sha256 == manifest.manifest_sha256
            assert tuple(
                (
                    unit.ordinal,
                    unit.source_resource_id,
                    unit.source_alias,
                    unit.institution_id,
                    unit.institution_name,
                    unit.business_date,
                )
                for unit in value.units
            ) == tuple(
                (
                    unit.ordinal,
                    unit.batch_identity.source_resource_id,
                    unit.source_alias,
                    unit.batch_identity.institution_id,
                    next(
                        item.name
                        for item in manifest.institutions
                        if item.institution_id == unit.batch_identity.institution_id
                    ),
                    unit.batch_identity.business_date,
                )
                for unit in manifest.units
            )

        return {
            "invoke": lambda fault: fault.register(manifest),
            "assert_exact": assert_registration,
        }

    repository.register(manifest)
    if mutation == "intent":
        _record_initial_approval(repository, manifest)

        def assert_intent(value: P0ExecutionIntent) -> None:
            first = manifest.units[0]
            assert (
                value.intent_token,
                value.campaign_id,
                value.ordinal,
                value.manifest_sha256,
                value.source_resource_id,
                value.source_alias,
                value.institution_id,
                value.business_date,
                value.source_start_date,
                value.source_end_date,
                value.source_limit,
                value.cli_artifact_sha256,
                value.cli_version,
            ) == (
                "d" * 64,
                manifest.campaign_id,
                1,
                manifest.manifest_sha256,
                first.batch_identity.source_resource_id,
                first.source_alias,
                first.batch_identity.institution_id,
                first.batch_identity.business_date,
                first.batch_identity.business_date,
                first.batch_identity.business_date,
                None,
                CLI_ARTIFACT_SHA256,
                CLI_VERSION,
            )

        return {
            "invoke": lambda fault: fault.create_intent(
                manifest.campaign_id,
                manifest.manifest_sha256,
                cli_artifact_sha256=CLI_ARTIFACT_SHA256,
                cli_version=CLI_VERSION,
                managed_binding=BINDING,
            ),
            "assert_exact": assert_intent,
        }

    intent = _create_intent(repository, manifest)
    with mysql_engine.begin() as connection:
        source_unit_id, source_attempt_id, package_id, input_version_id = (
            _insert_matching_round2_and_input_evidence(
                connection,
                manifest,
                include_input=mutation == "input",
                omit_package=mutation in {"source", "continuation"},
                source_run_id=intent.intent_token,
            )
        )
    if mutation == "source":

        def invoke_source(fault: P0CampaignRepository) -> P0UnitEvidence:
            return _attach_exact_source(
                fault,
                manifest,
                intent.intent_token,
                smartbi_unit_id=source_unit_id,
                smartbi_attempt_id=source_attempt_id,
                smartbi_package_id=None,
            )

        def assert_source(value: P0UnitEvidence) -> None:
            assert (
                value.ordinal,
                value.smartbi_unit_id,
                value.smartbi_attempt_id,
                value.smartbi_package_id,
                value.intent_token,
                value.formal_launch_consumed,
                value.control_state,
            ) == (1, source_unit_id, source_attempt_id, None, intent.intent_token, True, "halted")

        return {"invoke": invoke_source, "assert_exact": assert_source}

    if mutation == "input":
        assert package_id is not None and input_version_id is not None
        _attach_exact_source(
            repository,
            manifest,
            intent.intent_token,
            smartbi_unit_id=source_unit_id,
            smartbi_attempt_id=source_attempt_id,
            smartbi_package_id=package_id,
        )
        input_hex = input_version_id.hex()

        def assert_input(value: P0UnitEvidence) -> None:
            assert (
                value.input_version_id,
                value.smartbi_package_id,
                value.control_state,
                value.formal_launch_consumed,
            ) == (input_hex, package_id, "complete", True)

        return {
            "invoke": lambda fault: fault.attach_input_evidence(
                manifest.campaign_id, 1, manifest.manifest_sha256, input_hex
            ),
            "assert_exact": assert_input,
            "input_version_id": input_version_id,
        }

    _attach_exact_source(
        repository,
        manifest,
        intent.intent_token,
        smartbi_unit_id=source_unit_id,
        smartbi_attempt_id=source_attempt_id,
        smartbi_package_id=None,
    )
    approval = (
        "e" * 64,
        manifest.campaign_id,
        manifest.manifest_sha256,
        "a" * 64,
        "b" * 64,
        "ops.user@example.internal",
        _database_now(mysql_engine),
    )
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
            + APPROVAL_BINDING_SQL
            + ",%s,%s)",
            approval,
        ).close()
    decision = P0ContinuationDecision(
        continuation_token="f" * 64,
        approval_token=approval[0],
        campaign_id=manifest.campaign_id,
        manifest_sha256=manifest.manifest_sha256,
        affected_ordinal=1,
        target_ordinal=2,
        actor="ops.user@example.internal",
        classified_cause="incomplete_extraction",
        evidence_sha256="c" * 64,
        scope_assessment="unit_local",
        renewed_readiness_sha256="b" * 64,
        created_at_utc=_database_now(mysql_engine).replace(tzinfo=timezone.utc),
    )
    return {
        "invoke": lambda fault: fault.record_continuation(decision),
        "assert_exact": lambda value: value == decision or pytest.fail("continuation mismatch"),
    }


class _CommitLossConnection:
    def __init__(
        self,
        connection: object,
        trigger: list[bool],
        boundary: str,
        after_commit: Any,
    ) -> None:
        self._connection = connection
        self._trigger = trigger
        self._boundary = boundary
        self._after_commit = after_commit

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)

    def commit(self) -> None:
        if not self._trigger[0]:
            self._connection.commit()  # type: ignore[attr-defined]
            return
        self._trigger[0] = False
        if self._boundary == "before_commit":
            self._connection.rollback()  # type: ignore[attr-defined]
        else:
            self._connection.commit()  # type: ignore[attr-defined]
            if self._after_commit is not None:
                self._after_commit()
        raise PyMySqlOperationalError(2013, "synthetic lost commit acknowledgement")


def _commit_loss_engine(
    mysql_engine: Engine,
    boundary: str,
    after_commit: Any = None,
) -> Engine:
    trigger = [True]
    url = mysql_engine.url

    def connect() -> _CommitLossConnection:
        connection = pymysql.connect(
            host=str(url.host),
            port=int(url.port or 3306),
            user=str(url.username),
            password=str(url.password),
            database=str(url.database),
        )
        return _CommitLossConnection(connection, trigger, boundary, after_commit)

    return create_engine("mysql+pymysql://", creator=connect, poolclass=NullPool)


def _insert_matching_round2_and_input_evidence(
    connection: Connection,
    manifest: P0CampaignManifest,
    *,
    source_run_id: str = "01K5N7PYN6H0W7M4G3N9C3D2AA",
    duplicate_attempt: bool = False,
    wrong_input_hash: bool = False,
    omit_package: bool = False,
    include_input: bool = True,
    package_count: int | None = COMPLETE_ROWS,
) -> tuple[int, int, int | None, bytes | None]:
    unit = manifest.units[0]
    identity = unit.batch_identity
    now = datetime(2026, 10, 8, 0, 30)
    package_sha256 = b"p" * 32
    source_unit_id = connection.execute(
        text(
            "SELECT unit_id FROM smartbi_extraction_unit "
            "WHERE source_resource_id=:source AND institution_id=:institution "
            "AND business_date=:business_date"
        ),
        {
            "source": identity.source_resource_id,
            "institution": identity.institution_id,
            "business_date": identity.business_date,
        },
    ).scalar_one_or_none()
    if source_unit_id is None:
        source_unit_id = connection.execute(
            text(
                "INSERT INTO smartbi_extraction_unit "
                "(source_resource_id,institution_id,business_date,status,fencing_token,"
                "created_at_utc,updated_at_utc) VALUES "
                "(:source,:institution,:business_date,'acknowledged',1,:now,:now)"
            ),
            {
                "source": identity.source_resource_id,
                "institution": identity.institution_id,
                "business_date": identity.business_date,
                "now": now,
            },
        ).lastrowid
    else:
        connection.execute(
            text(
                "UPDATE smartbi_extraction_unit SET status='acknowledged',fencing_token=1,"
                "updated_at_utc=:now WHERE unit_id=:unit"
            ),
            {"now": now, "unit": source_unit_id},
        )
    source_unit_id = int(source_unit_id)
    source_attempt_id = int(
        connection.execute(
            text(
                "INSERT INTO smartbi_extraction_attempt "
                "(unit_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind,"
                "fencing_token,status,source_effect_state,source_effect_generation,"
                "source_effect_started_at_utc,source_effect_stopped_at_utc,started_at_utc,"
                "finished_at_utc) VALUES "
                "(:unit,'p0-durable-attempt',:source_run,1,1,'source',1,'extracted','stopped',1,"
                ":now,:now,:now,:now)"
            ),
            {"unit": source_unit_id, "source_run": source_run_id, "now": now},
        ).lastrowid
    )
    if duplicate_attempt:
        connection.execute(
            text(
                "INSERT INTO smartbi_extraction_attempt "
                "(unit_id,run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind,"
                "fencing_token,status,source_effect_state,source_effect_generation,"
                "source_effect_started_at_utc,source_effect_stopped_at_utc,started_at_utc,"
                "finished_at_utc) VALUES "
                "(:unit,'p0-duplicate-attempt',:source_run,1,1,'source',1,'failed','stopped',1,"
                ":now,:now,:now,:now)"
            ),
            {"unit": source_unit_id, "source_run": "B" * 26, "now": now},
        )
    package_id: int | None = None
    if not omit_package:
        relative_identity = (
            f"card_order2.v1/{identity.institution_id}/"
            f"{identity.business_date.isoformat()}/{source_run_id}"
        )
        package_id = int(
            connection.execute(
                text(
                    "INSERT INTO smartbi_package "
                    "(unit_id,attempt_id,relative_identity,package_sha256,verified_at_utc,"
                    "confirmed_at_utc,cli_row_count,cli_total_rows,parsed_row_count,"
                    "manifest_raw_row_count) VALUES "
                    "(:unit,:attempt,:identity,:digest,:now,:now,:count,:count,:count,:count)"
                ),
                {
                    "unit": source_unit_id,
                    "attempt": source_attempt_id,
                    "identity": relative_identity,
                    "digest": package_sha256,
                    "now": now,
                    "count": package_count,
                },
            ).lastrowid
        )
        connection.execute(
            text(
                "UPDATE smartbi_extraction_attempt "
                "SET package_candidate_identity=:identity,package_candidate_sha256=:digest "
                "WHERE attempt_id=:attempt"
            ),
            {
                "identity": relative_identity,
                "digest": package_sha256,
                "attempt": source_attempt_id,
            },
        )
    if not include_input:
        return source_unit_id, source_attempt_id, package_id, None

    batch_id = int(
        connection.execute(
            text(
                "INSERT INTO ingestion_batch "
                "(source_resource_id,institution_id,business_date,status,created_at_utc,"
                "updated_at_utc) VALUES "
                "(:source,:institution,:business_date,'committed',:now,:now)"
            ),
            {
                "source": identity.source_resource_id,
                "institution": identity.institution_id,
                "business_date": identity.business_date,
                "now": now,
            },
        ).lastrowid
    )
    input_version_id = b"i" * 32
    input_sha256 = b"x" * 32 if wrong_input_hash else package_sha256
    connection.execute(
        text(
            "INSERT INTO ingestion_attempt "
            "(batch_id,run_id,attempt_number,stage,status,started_at_utc,finished_at_utc,"
            "raw_sha256,raw_size_bytes,schema_version,parser_version,dedup_version,raw_count,"
            "parsed_count,accepted_count,duplicate_count,conflict_count,quarantined_count) "
            "VALUES (:batch,:run,1,'input_commit','committed',:now,:now,:raw,1,'v1','v1','v1',"
            "0,0,0,0,0,0)"
        ),
        {
            "batch": batch_id,
            "run": source_run_id,
            "now": now,
            "raw": input_sha256,
        },
    )
    connection.execute(
        text(
            "INSERT INTO input_version "
            "(input_version_id,batch_id,run_id,attempt_number,raw_sha256,schema_version,"
            "parser_version,dedup_version,accepted_content_sha256,raw_count,parsed_count,"
            "accepted_count,duplicate_count,conflict_count,quarantined_count,committed_at_utc) "
            "VALUES (:input,:batch,:run,1,:raw,'v1','v1','v1',:accepted,0,0,0,0,0,0,:now)"
        ),
        {
            "input": input_version_id,
            "batch": batch_id,
            "run": source_run_id,
            "raw": input_sha256,
            "accepted": hashlib.sha256(b"[]").digest(),
            "now": now,
        },
    )
    connection.execute(
        text(
            "UPDATE ingestion_attempt SET committed_input_version_id=:input "
            "WHERE batch_id=:batch AND run_id=:run AND attempt_number=1"
        ),
        {"input": input_version_id, "batch": batch_id, "run": source_run_id},
    )
    connection.execute(
        text(
            "INSERT INTO ingestion_checkpoint "
            "(source_resource_id,institution_id,confirmed_business_date,revision,updated_at_utc) "
            "VALUES (:source,:institution,:business_date,1,:now) "
            "ON DUPLICATE KEY UPDATE confirmed_business_date=:business_date,"
            "revision=revision+1,updated_at_utc=:now"
        ),
        {
            "source": identity.source_resource_id,
            "institution": identity.institution_id,
            "business_date": identity.business_date,
            "now": now,
        },
    )
    return source_unit_id, source_attempt_id, package_id, input_version_id


def _database_now(mysql_engine: Engine) -> datetime:
    with mysql_engine.connect() as connection:
        return connection.exec_driver_sql("SELECT UTC_TIMESTAMP(6)").scalar_one()


def _create_intent(
    repository: P0CampaignRepository,
    manifest: P0CampaignManifest,
    *,
    approved_at: datetime | None = None,
) -> P0ExecutionIntent:
    _record_initial_approval(repository, manifest, approved_at=approved_at)
    return repository.create_intent(
        manifest.campaign_id,
        manifest.manifest_sha256,
        cli_artifact_sha256=CLI_ARTIFACT_SHA256,
        cli_version=CLI_VERSION,
        managed_binding=BINDING,
    )


def _record_initial_approval(
    repository: P0CampaignRepository,
    manifest: P0CampaignManifest,
    *,
    approved_at: datetime | None = None,
) -> None:
    with repository._engine.begin() as connection:
        if (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM p0_managed_node_approval WHERE campaign_id=%s",
                (manifest.campaign_id,),
            ).scalar_one()
            == 0
        ):
            connection.exec_driver_sql(
                "CALL record_p0_managed_node_approval(%s,%s,%s,%s,%s,"
                + APPROVAL_BINDING_SQL
                + ",%s,%s)",
                (
                    "6" * 64,
                    manifest.campaign_id,
                    manifest.manifest_sha256,
                    "7" * 64,
                    "8" * 64,
                    "ops.user",
                    (
                        approved_at.astimezone(timezone.utc).replace(tzinfo=None)
                        if approved_at is not None
                        else connection.exec_driver_sql("SELECT UTC_TIMESTAMP(6)").scalar_one()
                    ),
                ),
            ).close()


def _attach_exact_source(
    repository: P0CampaignRepository,
    manifest: P0CampaignManifest,
    intent_token: str,
    *,
    smartbi_unit_id: int,
    smartbi_attempt_id: int,
    smartbi_package_id: int | None,
) -> P0UnitEvidence:
    return repository.attach_source_evidence(
        manifest.campaign_id,
        1,
        manifest.manifest_sha256,
        intent_token=intent_token,
        smartbi_unit_id=smartbi_unit_id,
        smartbi_attempt_id=smartbi_attempt_id,
        smartbi_package_id=smartbi_package_id,
        cli_artifact_sha256=CLI_ARTIFACT_SHA256,
        cli_version=CLI_VERSION,
        managed_binding=BINDING,
        cli_row_count=COMPLETE_ROWS if smartbi_package_id is not None else None,
        cli_total_rows=COMPLETE_ROWS if smartbi_package_id is not None else None,
        parsed_row_count=COMPLETE_ROWS if smartbi_package_id is not None else None,
        manifest_raw_row_count=COMPLETE_ROWS if smartbi_package_id is not None else None,
    )


def _delete_p0_evidence(connection: Connection) -> None:
    for table in (
        "p0_continuation_audit",
        "p0_execution_intent",
        "p0_managed_node_approval",
        "p0_campaign_unit",
        "p0_campaign",
    ):
        connection.exec_driver_sql(f"DELETE FROM `{table}`")
    connection.exec_driver_sql("UPDATE `ingestion_attempt` SET `committed_input_version_id` = NULL")
    for table in (
        "input_version_member",
        "ingestion_checkpoint",
        "input_version",
        "ingestion_row_finding",
        "ods_card_order_current",
        "ods_card_order_conflict_version",
        "ods_card_order_version",
        "ingestion_attempt",
        "ingestion_batch",
        "smartbi_source_effect_resolution",
        "smartbi_extraction_checkpoint",
        "smartbi_package",
        "smartbi_extraction_attempt",
        "smartbi_extraction_unit",
    ):
        connection.exec_driver_sql(f"DELETE FROM `{table}`")
