"""Deferred real-MySQL Task 4 tests; seed RAW evidence without a source runner."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from cardbi.ingestion.card_order2.pipeline import ingest_verified_card_order2
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS, CARD_ORDER2_COLUMN_INDEX
from cardbi.ingestion.raw_verifier import verify_raw_package
from cardbi.connector.models import ExtractionRequest
from cardbi.connector.smartbi.artifact import SmartBiArtifactEvidence
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile
from cardbi.connector.smartbi.encoding import canonicalize_smartbi_csv
from cardbi.connector.smartbi.native_result import NormalizedExtractionResult
from cardbi.connector.smartbi.package import RawPackagePublisher, SafeExtractorMetadata
from cardbi.p0.ingestion import P0IngestionService, P0InputIntegrityError, P0InputStatus
from cardbi.p0.repository import (
    P0CampaignRepository,
    P0CampaignConflictError,
    P0CampaignIntegrityError,
)
from cardbi.persistence.errors import PersistenceErrorCode, SafePersistenceError
from cardbi.persistence.mapping import InputCommitAttemptMetadata, build_input_commit_command
from cardbi.persistence.repository import MySqlInputCommitRepository
from cardbi.persistence.service import InputCommitService
from tests.integration.mysql.test_p0_campaign import (
    CLI_ARTIFACT_SHA256,
    CLI_VERSION,
    _insert_matching_round2_and_input_evidence,
)
from tests.integration.mysql.test_p0_current_authorization import _converged_test_roles
from tests.unit.p0.test_ingestion import MANIFEST, _raw as _historical_raw, _row


pytestmark = pytest.mark.integration


def _raw(root, rows, *, run_id="a" * 64, artifact_sha256=CLI_ARTIFACT_SHA256, version=CLI_VERSION):
    """Use the real V2 publisher; the historical seed is only synthetic source bytes."""
    seed_root = root.parent / "synthetic-source"
    seed = _historical_raw(seed_root, rows, run_id=run_id)
    staging = root.parent / "synthetic-publish-staging"
    staging.mkdir()
    root.mkdir(exist_ok=True)
    capability = SmartBiCliCapabilityProfile(
        1,
        "smartbi-native-query-v1",
        "business-view-query-v1",
        "native-ok-data-meta-v1",
        "explicit-limit-zero-v1",
        "exact-card-order2-header-detect-v1",
        "cli-existing-encrypted-profile-v1",
    )
    artifact = SmartBiArtifactEvidence(
        artifact_sha256, version, capability.profile_id, capability.sha256
    )
    now = datetime(2026, 8, 2, 1, tzinfo=UTC)
    evidence = canonicalize_smartbi_csv(
        seed_root / seed.relative_identity / "data.csv",
        CARD_ORDER2_COLUMNS,
        len(rows),
        private_candidate_root=staging,
    )
    try:
        published = RawPackagePublisher(
            staging_root=staging, raw_root=root, max_data_bytes=1_000_000
        ).publish(
            ExtractionRequest(
                seed.batch_identity,
                run_id,
                1,
                {
                    "source_alias": "card_order2.v1",
                    "institution_id": seed.batch_identity.institution_id,
                    "start_date": seed.batch_identity.business_date.isoformat(),
                    "end_date": seed.batch_identity.business_date.isoformat(),
                },
            ),
            NormalizedExtractionResult(
                seed.batch_identity,
                len(rows),
                len(rows),
                artifact,
                now + timedelta(days=90),
                now + timedelta(days=1),
            ),
            evidence,
            SafeExtractorMetadata(
                "synthetic-card-order2",
                "smartbi_cli",
                "1.0.0",
                "synthetic-node",
                "sensitive",
                "utf-8",
                now,
                now + timedelta(minutes=1),
            ),
            artifact=artifact,
            capability=capability,
        )
    finally:
        evidence.close()
    return replace(
        seed,
        relative_identity=published.relative_directory,
        raw_sha256=published.manifest.data_file_sha256,
    )


@pytest.fixture
def input_case(p0_harness):
    h = p0_harness
    engine, repository = h.engine, h.repository
    h.approve()
    intent = h.intent()
    raw = _raw(
        h.raw,
        [_row(), _row(), _row(系统流水号="trace-2", 交易状态="失败")],
        run_id=intent.intent_token,
        artifact_sha256=h._settings.executable_sha256,
        version=h._settings.approved_tool_version,
    )
    with engine.begin() as connection:
        unit_id, attempt_id, package_id, _ = _insert_matching_round2_and_input_evidence(
            connection,
            MANIFEST,
            source_run_id=intent.intent_token,
            include_input=False,
            package_count=3,
        )
        connection.exec_driver_sql(
            "UPDATE smartbi_package SET package_sha256=UNHEX(%s) WHERE package_id=%s",
            (raw.raw_sha256, package_id),
        )
        connection.exec_driver_sql(
            "UPDATE smartbi_extraction_attempt SET package_candidate_sha256=UNHEX(%s) "
            "WHERE attempt_id=%s",
            (raw.raw_sha256, attempt_id),
        )
    repository.attach_source_evidence(
        MANIFEST.campaign_id,
        1,
        MANIFEST.manifest_sha256,
        intent_token=intent.intent_token,
        smartbi_unit_id=unit_id,
        smartbi_attempt_id=attempt_id,
        smartbi_package_id=package_id,
        cli_artifact_sha256=h._settings.executable_sha256,
        cli_version=h._settings.approved_tool_version,
        managed_binding=h.managed_binding,
        cli_row_count=3,
        cli_total_rows=3,
        parsed_row_count=3,
        manifest_raw_row_count=3,
    )
    return engine, repository, h.raw, raw


def _service(case, *, repository=None, repository_factory=MySqlInputCommitRepository):
    engine, original, root, _raw_evidence = case
    commits = InputCommitService(
        connection_factory=engine.connect,
        repository_factory=repository_factory,
        max_attempts=3,
        retry_backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )
    return P0IngestionService(
        manifest=MANIFEST,
        repository=repository or original,
        input_commit_service=commits,
        raw_root=root,
        max_data_bytes=1_000_000,
    )


def _counts(engine):
    with engine.connect() as connection:
        return tuple(
            connection.exec_driver_sql(f"SELECT COUNT(*) FROM {table}").scalar_one()
            for table in (
                "smartbi_extraction_attempt",
                "input_version",
                "ingestion_attempt",
                "ods_card_order_current",
                "input_version_member",
            )
        ) + (
            connection.exec_driver_sql(
                "SELECT COALESCE(SUM(source_effect_generation),0) FROM smartbi_extraction_attempt"
            ).scalar_one(),
        )


def test_first_commit_and_identical_raw_replay_preserve_source_counters(input_case, monkeypatch):
    def forbidden_child(*_args, **_kwargs):
        pytest.fail("RAW ingestion attempted to launch a child")

    monkeypatch.setattr("subprocess.Popen", forbidden_child)
    engine, repository, root, raw = input_case
    before = {p.name: p.read_bytes() for p in (root / raw.relative_identity).iterdir()}
    first = _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert first.status is P0InputStatus.COMMITTED
    assert _counts(engine) == (1, 1, 1, 2, 2, 1)
    replay = _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert replay.status is P0InputStatus.ALREADY_COMMITTED
    assert replay.input_version_id == first.input_version_id
    assert _counts(engine) == (1, 1, 1, 2, 2, 1)
    assert repository.inspect_input_commit(first.input_version_id).is_fully_committed
    assert (
        repository.inspect_input_attachment(
            MANIFEST.campaign_id,
            1,
            first.input_version_id,
        ).input_version_id
        == first.input_version_id
    )
    assert before == {p.name: p.read_bytes() for p in (root / raw.relative_identity).iterdir()}


@pytest.mark.parametrize("when", ["before", "after"])
def test_connection_loss_around_input_commit_recovers_one_input(input_case, when):
    fired = False

    class DisconnectingRepository(MySqlInputCommitRepository):
        def commit(self, command):
            nonlocal fired
            if fired:
                return super().commit(command)
            fired = True
            if when == "after":
                super().commit(command)
            raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)

    outcome = _service(input_case, repository_factory=DisconnectingRepository).commit_unit(
        MANIFEST.campaign_id,
        1,
    )
    assert outcome.status in {P0InputStatus.COMMITTED, P0InputStatus.ALREADY_COMMITTED}
    assert _counts(input_case[0]) == (1, 1, 1, 2, 2, 1)
    assert (
        input_case[1].inspect_input_attachment(
            MANIFEST.campaign_id,
            1,
            outcome.input_version_id,
        )
        is not None
    )


def test_adopts_existing_unattached_input_version(input_case):
    engine, repository, root, raw = input_case
    package = verify_raw_package(root / raw.relative_identity, 1, 1_000_000)
    command = build_input_commit_command(
        ingest_verified_card_order2(package),
        package,
        CARD_ORDER2_COLUMN_INDEX,
        InputCommitAttemptMetadata(
            1,
            package.manifest.started_at,
            package.manifest.finished_at,
            "card_order2.v1",
            "AUB",
        ),
    )
    with engine.connect() as connection:
        first = MySqlInputCommitRepository(connection).commit(command)
    assert (
        repository.inspect_input_attachment(MANIFEST.campaign_id, 1, first.input_version_id) is None
    )
    adopted = _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert adopted.status is P0InputStatus.ALREADY_COMMITTED
    assert adopted.input_version_id == first.input_version_id
    assert _counts(engine) == (1, 1, 1, 2, 2, 1)


@pytest.mark.parametrize("component", ["member", "current", "finding", "checkpoint"])
def test_partial_commit_integrity_halts_without_attachment(input_case, component):
    engine, repository, _root, _raw_evidence = input_case
    attach = repository.attach_input_evidence
    repository.attach_input_evidence = lambda *_args: (_ for _ in ()).throw(RuntimeError())
    committed = _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert committed.status is P0InputStatus.INPUT_COMMITTED
    repository.attach_input_evidence = attach
    table = {
        "member": "input_version_member",
        "current": "ods_card_order_current",
        "finding": "ingestion_row_finding",
        "checkpoint": "ingestion_checkpoint",
    }[component]
    with engine.begin() as connection:
        connection.exec_driver_sql(f"DELETE FROM {table}")
    with pytest.raises(P0InputIntegrityError):
        _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert repository.inspect(MANIFEST.campaign_id).units[0].input_version_id is None
    assert _counts(engine)[0] == 1


@pytest.mark.parametrize("when", ["before", "after"])
def test_attachment_loss_inspects_exact_tuple_then_recovers(input_case, when, monkeypatch):
    engine, repository, _root, _raw_evidence = input_case
    original = repository.attach_input_evidence
    inspected = []
    inspect = repository.inspect_input_attachment

    def lost(*args):
        if when == "after":
            original(*args)
        raise RuntimeError("private-driver-detail")

    def inspect_tuple(*args):
        inspected.append(args)
        return inspect(*args)

    monkeypatch.setattr(repository, "attach_input_evidence", lost)
    monkeypatch.setattr(repository, "inspect_input_attachment", inspect_tuple)
    outcome = _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert inspected == [(MANIFEST.campaign_id, 1, outcome.input_version_id)]
    assert outcome.status is (
        P0InputStatus.INPUT_COMMITTED if when == "before" else P0InputStatus.COMMITTED
    )
    monkeypatch.setattr(repository, "attach_input_evidence", original)
    replay = _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert replay.status is P0InputStatus.ALREADY_COMMITTED
    assert _counts(engine) == (1, 1, 1, 2, 2, 1)


def test_attachment_inspection_does_not_accept_another_tuple(input_case):
    _engine, repository, _root, _raw_evidence = input_case
    outcome = _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert (
        repository.inspect_input_attachment(MANIFEST.campaign_id, 2, outcome.input_version_id)
        is None
    )
    with pytest.raises(P0CampaignConflictError):
        repository.inspect_input_attachment(MANIFEST.campaign_id, 1, "b" * 64)
    with pytest.raises(P0CampaignConflictError):
        repository.attach_input_evidence(MANIFEST.campaign_id, 1, "b" * 64)
    assert (
        repository.inspect(MANIFEST.campaign_id).units[0].input_version_id
        == outcome.input_version_id
    )


def test_ingestion_alone_can_attach_and_collector_is_rejected(input_case):
    engine, _repository, root, raw = input_case
    with _converged_test_roles(engine) as roles:
        ingestion = P0CampaignRepository(roles["ingestion"])
        service = _service((roles["ingestion"], ingestion, root, raw))
        outcome = service.commit_unit(MANIFEST.campaign_id, 1)
        assert outcome.status is P0InputStatus.COMMITTED
        collector = P0CampaignRepository(roles["collector"])
        with pytest.raises((P0CampaignIntegrityError, SafePersistenceError)):
            collector.attach_input_evidence(MANIFEST.campaign_id, 1, outcome.input_version_id)
        assert _counts(engine) == (1, 1, 1, 2, 2, 1)


def test_durable_package_lineage_drift_prevents_any_input(input_case, monkeypatch):
    engine, repository, _root, _raw_evidence = input_case
    raw = repository.resolve_raw_input(MANIFEST.campaign_id, 1, MANIFEST.manifest_sha256)
    monkeypatch.setattr(
        repository, "resolve_raw_input", lambda *_args: replace(raw, run_id="b" * 64)
    )
    with pytest.raises(P0InputIntegrityError):
        _service(input_case).commit_unit(MANIFEST.campaign_id, 1)
    assert _counts(engine) == (1, 0, 0, 0, 0, 1)
