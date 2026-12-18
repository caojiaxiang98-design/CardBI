"""Verified Important findings exercised against the isolated MySQL boundary."""

from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy.exc import DBAPIError

from cardbi.p0.coordinator import (
    P0ActionKind,
    P0CoordinatorConflictError,
    P0CoordinatorIntegrityError,
)
from cardbi.p0.repository import P0CampaignRepository, P0CampaignStoppedError
from tests.integration.mysql.test_p0_current_authorization import (
    _converged_test_roles,
    _halt,
    _renewal,
)
from tests.integration.mysql.test_p0_campaign import (
    _insert_matching_round2_and_input_evidence,
    COMPLETE_ROWS,
)
from tests.integration.p0.conftest import EffectCounts


def test_next_action_without_approval_stops_without_side_effects(p0_harness):
    h = p0_harness
    h.repository.register(h.manifest)
    action = h.coordinator().next_action(h.manifest.campaign_id)
    assert action.kind is P0ActionKind.STOPPED
    assert h.counts() == EffectCounts(0, 0, 0)
    with h.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 0
        )


def test_collector_coordinator_recovers_source_and_ingestion_attaches_input(
    p0_harness, monkeypatch
):
    h = p0_harness
    h.approve()
    with _converged_test_roles(h.engine) as roles:
        collector = P0CampaignRepository(roles["collector"])
        ingestion = P0CampaignRepository(roles["ingestion"])
        # The real extractor ledger also uses the converged collector role.
        h.engine = roles["collector"]
        h.repository = collector
        extractor = h.extractor()
        extract = extractor.extract
        packages = []

        class CrashAfterPackage(BaseException):
            pass

        def crash_after_package(request):
            result = extract(request)
            packages.append(result.package_directory)
            raise CrashAfterPackage()

        monkeypatch.setattr(extractor, "extract", crash_after_package)
        coordinator = h.coordinator(extractor)
        coordinator._input_repository = ingestion
        with pytest.raises(CrashAfterPackage):
            coordinator.execute_next(h.manifest.campaign_id, h.manifest.manifest_sha256)
        assert coordinator.next_action(h.manifest.campaign_id).kind is P0ActionKind.INGEST_RAW
        assert h.counts() == EffectCounts(1, 1, 1)
        package = collector.inspect(h.manifest.campaign_id).units[0]
        h.engine = roles["ingestion"]
        input_id = h.commit_package(
            h.raw.joinpath(
                h.manifest.units[0].source_alias,
                package.institution_id,
                str(package.business_date),
                package.intent_token,
            )
            .relative_to(h.raw)
            .as_posix()
        )
        ingestion.reconcile_input(h.manifest)
        assert collector.inspect(h.manifest.campaign_id).units[0].input_version_id == input_id
        with roles["collector"].begin() as connection, pytest.raises(DBAPIError):
            connection.exec_driver_sql(
                "CALL attach_p0_input_evidence(%s,1,%s,%s,NULL)",
                (h.manifest.campaign_id, h.manifest.manifest_sha256, input_id),
            )


def test_failed_current_readiness_creates_zero_intents_attempts_children(p0_harness, monkeypatch):
    h = p0_harness
    h.approve()
    coordinator = h.coordinator()
    # Inject a real failed readiness report at its external probe boundary.
    from tests.unit.p0.test_readiness import _approved

    service, probe = _approved(h.manifest)
    probe.snapshot = replace(probe.snapshot, available_disk_bytes=0)
    coordinator._readiness = service
    with pytest.raises(P0CoordinatorConflictError, match="readiness"):
        coordinator.execute_next(h.manifest.campaign_id, h.manifest.manifest_sha256)
    assert h.counts() == EffectCounts(0, 0, 0)
    with h.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 0
        )


def test_selection_completion_race_never_commits_a_different_intent(p0_harness, monkeypatch):
    h = p0_harness
    h.approve()
    create = h.repository.create_intent
    entered = []

    def complete_selected():
        first = create(
            h.manifest.campaign_id,
            h.manifest.manifest_sha256,
            cli_artifact_sha256=h._settings.executable_sha256,
            cli_version=h._settings.approved_tool_version,
            managed_binding=h.managed_binding,
        )
        with h.engine.begin() as connection:
            unit, attempt, package, input_id = _insert_matching_round2_and_input_evidence(
                connection, h.manifest, source_run_id=first.intent_token
            )
        h.repository.attach_source_evidence(
            h.manifest.campaign_id,
            1,
            h.manifest.manifest_sha256,
            intent_token=first.intent_token,
            smartbi_unit_id=unit,
            smartbi_attempt_id=attempt,
            smartbi_package_id=package,
            cli_artifact_sha256=h._settings.executable_sha256,
            cli_version=h._settings.approved_tool_version,
            managed_binding=h.managed_binding,
            cli_row_count=COMPLETE_ROWS,
            cli_total_rows=COMPLETE_ROWS,
            parsed_row_count=COMPLETE_ROWS,
            manifest_raw_row_count=COMPLETE_ROWS,
        )
        h.repository.attach_input_evidence(
            h.manifest.campaign_id, 1, h.manifest.manifest_sha256, input_id.hex()
        )
        entered.append(True)

    def complete_selected_before_insert(*args, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(complete_selected).result(timeout=15)
        return create(*args, **kwargs)

    monkeypatch.setattr(h.repository, "create_intent", complete_selected_before_insert)
    with pytest.raises(
        (P0CoordinatorConflictError, P0CoordinatorIntegrityError, P0CampaignStoppedError)
    ):
        h.coordinator().execute_next(h.manifest.campaign_id, h.manifest.manifest_sha256)
    assert entered == [True]
    with h.engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT ordinal FROM p0_execution_intent ORDER BY ordinal"
        ).scalars().all() == [1]
    assert len(h.children) == 0


def test_superseded_readiness_tuple_rolls_back_intent_before_commit(p0_harness, monkeypatch):
    h = p0_harness
    h.approve()
    create = h.repository.create_intent

    def supersede(*args, **kwargs):
        _renewal(
            h.engine,
            h.manifest,
            cli_artifact_sha256=h._settings.executable_sha256,
            cli_version=h._settings.approved_tool_version,
            managed_binding=h.managed_binding,
        )
        return create(*args, **kwargs)

    monkeypatch.setattr(h.repository, "create_intent", supersede)
    with pytest.raises(P0CampaignStoppedError, match="readiness"):
        h.coordinator().execute_next(h.manifest.campaign_id, h.manifest.manifest_sha256)
    assert h.counts() == EffectCounts(0, 0, 0)
    with h.engine.connect() as connection:
        assert (
            connection.exec_driver_sql("SELECT COUNT(*) FROM p0_execution_intent").scalar_one() == 0
        )


def test_coordinator_honors_only_accepted_authoritative_continuation(p0_harness):
    h = p0_harness
    manifest, _, _, _, _, _ = _halt(h.repository, h.engine)
    assert h.coordinator().next_action(manifest.campaign_id).kind is P0ActionKind.STOPPED
    decision = _renewal(h.engine, manifest)
    h.repository.record_continuation(decision)
    action = h.coordinator().next_action(manifest.campaign_id)
    assert (action.kind, action.ordinal) == (P0ActionKind.EXECUTE_SOURCE, 2)
    assert h.repository.inspect(manifest.campaign_id).units[0].formal_launch_consumed
