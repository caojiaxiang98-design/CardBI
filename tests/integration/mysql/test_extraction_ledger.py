"""Real MySQL 8.4 tests for lease fencing, checkpoints, and recovery."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import csv
import io
import subprocess
import sys
from threading import Barrier, Event

import pytest
from sqlalchemy import Engine, event, text
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool
from pymysql.err import OperationalError
import pymysql
from cardbi.connector.smartbi.launch import LaunchIdentity

from cardbi.connector import ExtractionRequest, ExtractionStatus
from cardbi.connector.smartbi.ledger import (
    AttemptIdentity,
    AttemptKind,
    AttemptOutcome,
    _ExtractionLedgerRepository,
    ExtractionLedgerService,
    Lease,
    LeaseLostError,
    OrphanClaim,
    OrphanIdentity,
    OrphanKind,
    OrphanLocation,
    PackageConflictError,
    PackageEvidence,
    PublicationReservation,
    RecoveryAction,
    SourceEffectState,
    UnitIdentity,
)
from cardbi.connector.smartbi.operator import (
    ProcessAbsenceEvidence,
    ResolutionReason,
    SourceEffectResolutionOperator,
)
import cardbi.connector.smartbi.encoding as encoding_module
from cardbi.connector.smartbi.encoding import (
    CsvConversionError,
    RetainedCopyReclaimDisposition,
    canonicalize_gb18030_csv,
    canonicalize_smartbi_csv,
)
from cardbi.connector.smartbi.service import SmartBiCliExtractor, _orphan
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.connector.smartbi.artifact import SmartBiArtifactInspector
from cardbi.connector.smartbi.capability import SmartBiCliCapabilityProfile, SmartBiProfileMode
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
from cardbi.connector.smartbi.native_result import NormalizedExtractionResult
from cardbi.connector.smartbi.runner import ProcessOutcome, ProcessStatus
from tests.fixtures.fake_smartbi_cli import _row
from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS
from cardbi.persistence.errors import PersistenceErrorCode, SafePersistenceError
from cardbi.connector.smartbi.package import (
    ManagedPackageOrphanReclaimer,
    OrphanReclaimDisposition,
    PackageOrphanIdentity,
    PublicationEffect,
    RawPackagePublisher,
    SafeExtractorMetadata,
)
import cardbi.connector.smartbi.package as package_module


SYNTHETIC_CREDENTIAL_13 = "secret-value"


pytestmark = pytest.mark.integration
UTC = timezone.utc
NOW = datetime(2026, 9, 23, 1, 30, tzinfo=UTC)
IDENTITY = UnitIdentity("card_order2.v1", "inst-001", date(2026, 9, 23))


def _native_capability() -> SmartBiCliCapabilityProfile:
    return SmartBiCliCapabilityProfile(
        1,
        "smartbi-native-query-v1",
        "business-view-query-v1",
        "native-ok-data-meta-v1",
        "explicit-limit-zero-v1",
        "exact-card-order2-header-detect-v1",
        "cli-existing-encrypted-profile-v1",
    )


def _native_settings(root: Path, roots: dict[str, Path]) -> SmartBiSettings:
    """Inert approved artifact and opaque provisioned profile; no executable launch."""
    executable = root / "never-run-smartbi.exe"
    if not executable.exists():
        executable.write_bytes(b"synthetic-inert-not-an-executable")
    capability = _native_capability()
    capability_path = root / "capability.json"
    if not capability_path.exists():
        capability_path.write_bytes(capability.canonical_bytes())
    profile = root / "existing-profile" / ".smartbiaic"
    profile.mkdir(parents=True, exist_ok=True)
    config = profile / "config.json"
    if not config.exists():
        config.write_bytes(b"synthetic-opaque-encrypted-provisioning")
    return SmartBiSettings(
        executable,
        roots["raw"],
        roots["staging"],
        roots.get("temp", root / "temp"),
        "node-01",
        30,
        1,
        60,
        capability_profile_path=capability_path,
        capability_profile_sha256=capability.sha256,
        profile_root=profile.parent,
        profile_mode=SmartBiProfileMode.MANAGED_SERVICE,
        account_key="synthetic-private-account",
        tool_expires_at=NOW + timedelta(days=30),
        credential_expires_at=NOW + timedelta(days=1),
        executable_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
    )


def _native_profile(settings: SmartBiSettings) -> ExistingCliProfileBinding:
    return ExistingCliProfileBinding(
        settings.profile_root,
        settings.account_key,
        settings.profile_mode,
        "cli-existing-encrypted-profile-v1",
        acl_verifier=lambda _: True,
    )


def _native_inspector(settings: SmartBiSettings) -> SmartBiArtifactInspector:
    return SmartBiArtifactInspector(
        settings.executable,
        settings.executable_sha256,
        settings.capability_profile_path,
        settings.capability_profile_sha256,
        lambda _held, _args: b"future-synthetic-2099.1\n",
    )


def _native_process(output: Path, batch: BatchIdentity) -> ProcessOutcome:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(CARD_ORDER2_COLUMNS)
    writer.writerow(_row(batch.institution_id, batch.business_date.isoformat()))
    output.write_bytes(stream.getvalue().encode("utf-8"))
    return ProcessOutcome(
        ProcessStatus.SUCCEEDED,
        json.dumps(
            {
                "ok": True,
                "data": {"outputPath": str(output), "rowCount": 1},
                "meta": {"totalRows": 1},
            }
        ).encode("utf-8"),
        b"",
        0,
        NOW,
        NOW,
        False,
        True,
    )


def test_unresolved_source_effect_blocks_expired_reacquisition_until_audited_resolution(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "effect-run", NOW)

    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))

    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=21)
        )
        is None
    )
    assert repository.inspect_source_effect(attempt) is SourceEffectState.UNKNOWN
    assert (
        repository.recover_unit(
            IDENTITY,
            "worker-b",
            timedelta(seconds=20),
            lambda _relative: (_ for _ in ()).throw(AssertionError("must not verify package")),
            NOW + timedelta(seconds=21),
        )
        is RecoveryAction.RECOVERY_REQUIRED
    )

    evidence = ProcessAbsenceEvidence(
        identity=IDENTITY,
        unit_id=lease.unit_id,
        attempt_id=attempt,
        source_effect_generation=1,
        operator_identity="ops.user@example.internal",
        evidence_reference="urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000",
        evidence_sha256="a" * 64,
        observed_at_utc=NOW + timedelta(seconds=21),
        reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
    )
    SourceEffectResolutionOperator(mysql_engine).record(evidence, NOW + timedelta(seconds=22))
    reacquired = repository.acquire_unit(
        IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=23)
    )
    assert reacquired is not None
    assert repository.inspect_source_effect(attempt) is SourceEffectState.UNKNOWN


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("operator_identity", "../secret"),
        ("evidence_reference", "C:\\private\\proof.txt"),
        ("evidence_sha256", "A" * 64),
        ("reason", "process_absence_verified"),
    ],
)
def test_process_absence_evidence_rejects_noncanonical_or_untyped_values(
    field: str, value: object
) -> None:
    values: dict[str, object] = {
        "identity": IDENTITY,
        "unit_id": 1,
        "attempt_id": 1,
        "source_effect_generation": 1,
        "operator_identity": "ops.user@example.internal",
        "evidence_reference": ("urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000"),
        "evidence_sha256": "a" * 64,
        "observed_at_utc": NOW,
        "reason": ResolutionReason.PROCESS_ABSENCE_VERIFIED,
    }
    values[field] = value

    with pytest.raises((TypeError, ValueError)):
        ProcessAbsenceEvidence(**values)  # type: ignore[arg-type]


def _effect_evidence(lease: Lease, attempt: int) -> ProcessAbsenceEvidence:
    return ProcessAbsenceEvidence(
        identity=IDENTITY,
        unit_id=lease.unit_id,
        attempt_id=attempt,
        source_effect_generation=1,
        operator_identity="ops.user@example.internal",
        evidence_reference="urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000",
        evidence_sha256="c" * 64,
        observed_at_utc=NOW + timedelta(seconds=21),
        reason=ResolutionReason.PROCESS_ABSENCE_VERIFIED,
    )


def test_tampered_resolution_binding_does_not_release_unresolved_effect(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "effect-tamper", NOW)
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO smartbi_source_effect_resolution "
            "(attempt_id,unit_id,source_effect_generation,source_resource_id,institution_id,business_date,operator_identity,"
            "database_actor,evidence_reference,evidence_sha256,observed_at_utc,reason,created_at_utc) "
            "VALUES (%s,%s,1,'wrong-source',%s,%s,'ops.user@example.internal',CURRENT_USER(),"
            "'urn:cardbi:process-absence:123e4567-e89b-42d3-a456-426614174000',%s,%s,"
            "'process_absence_verified',%s)",
            (
                attempt,
                lease.unit_id,
                IDENTITY.institution_id,
                IDENTITY.business_date,
                "c" * 64,
                NOW.replace(tzinfo=None),
                NOW.replace(tzinfo=None),
            ),
        )

    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=21)
        )
        is None
    )


def test_resolution_unknown_commit_is_accepted_only_after_exact_audit_inspection(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "effect-resolution-disconnect", NOW)
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    repository.mark_source_effect_unknown(lease, attempt, NOW + timedelta(seconds=2))
    operator_engine = _post_commit_disconnect_engine(mysql_engine)
    try:
        SourceEffectResolutionOperator(operator_engine).record(
            _effect_evidence(lease, attempt), NOW + timedelta(seconds=22)
        )
    finally:
        operator_engine.dispose()

    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=23)
        )
        is not None
    )


def test_concurrent_resolution_never_releases_effect_before_audit_commit(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "effect-resolution-race", NOW)
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    insert_reached = Event()
    allow_insert = Event()

    @event.listens_for(mysql_engine, "before_cursor_execute")
    def pause_resolution_insert(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if statement.startswith("CALL record_smartbi_source_effect_resolution"):
            insert_reached.set()
            assert allow_insert.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            SourceEffectResolutionOperator(mysql_engine).record,
            _effect_evidence(lease, attempt),
            NOW + timedelta(seconds=22),
        )
        assert insert_reached.wait(timeout=5)
        assert (
            repository.acquire_unit(
                IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=21)
            )
            is None
        )
        allow_insert.set()
        future.result(timeout=5)
    event.remove(mysql_engine, "before_cursor_execute", pause_resolution_insert)

    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=23)
        )
        is not None
    )


def test_confirmed_source_effect_stop_allows_safe_reacquisition_after_expiry(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=20), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "effect-run", NOW)
    repository.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    repository.mark_source_effect_stopped(lease, attempt, NOW + timedelta(seconds=2))

    assert repository.inspect_source_effect(attempt) is SourceEffectState.STOPPED
    assert (
        repository.acquire_unit(
            IDENTITY, "worker-b", timedelta(seconds=20), NOW + timedelta(seconds=21)
        )
        is not None
    )


def test_acknowledged_legacy_unknown_effect_remains_idempotently_complete(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    with mysql_engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO smartbi_extraction_unit "
            "(source_resource_id,institution_id,business_date,status,fencing_token,created_at_utc,updated_at_utc) "
            "VALUES (%s,%s,%s,'acknowledged',1,%s,%s)",
            (
                IDENTITY.source_resource_id,
                IDENTITY.institution_id,
                IDENTITY.business_date,
                NOW.replace(tzinfo=None),
                NOW.replace(tzinfo=None),
            ),
        )
        unit_id = connection.exec_driver_sql("SELECT LAST_INSERT_ID()").scalar_one()
        connection.exec_driver_sql(
            "INSERT INTO smartbi_extraction_attempt "
            "(unit_id,run_id,fencing_token,status,source_effect_state,started_at_utc) "
            "VALUES (%s,'legacy-acknowledged',1,'failed','unknown',%s)",
            (unit_id, NOW.replace(tzinfo=None)),
        )

    assert (
        _repo(mysql_engine).recover_unit(
            IDENTITY,
            "worker-b",
            timedelta(seconds=20),
            lambda _relative: (_ for _ in ()).throw(AssertionError("must not inspect package")),
            NOW + timedelta(seconds=21),
        )
        is RecoveryAction.ALREADY_ACKNOWLEDGED
    )


def test_source_effect_lifecycle_recovers_unknown_commit_by_inspection(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "effect-disconnect", NOW)

    active_engine = _post_commit_disconnect_engine(mysql_engine)
    active_service = ExtractionLedgerService(
        lambda: _ExtractionLedgerRepository(
            active_engine, initial_checkpoint_date=IDENTITY.business_date
        ),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )
    active_service.mark_source_effect_active(lease, attempt, NOW + timedelta(seconds=1))
    active_engine.dispose()
    assert repository.inspect_source_effect(attempt) is SourceEffectState.ACTIVE

    stopped_engine = _post_commit_disconnect_engine(mysql_engine)
    stopped_service = ExtractionLedgerService(
        lambda: _ExtractionLedgerRepository(
            stopped_engine, initial_checkpoint_date=IDENTITY.business_date
        ),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )
    stopped_service.mark_source_effect_stopped(lease, attempt, NOW + timedelta(seconds=2))
    stopped_engine.dispose()
    assert repository.inspect_source_effect(attempt) is SourceEffectState.STOPPED


class _DisconnectAfterCommit:
    def __init__(self, connection: object, trigger: list[bool]) -> None:
        self._connection = connection
        self._trigger = trigger

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)

    def commit(self) -> None:
        self._connection.commit()  # type: ignore[attr-defined]
        if self._trigger[0]:
            self._trigger[0] = False
            self._connection.close()  # type: ignore[attr-defined]
            raise OperationalError(2013, "connection lost after commit")


def _post_commit_disconnect_engine(mysql_engine: Engine) -> Engine:
    trigger = [True]
    url = mysql_engine.url

    def connect() -> _DisconnectAfterCommit:
        connection = pymysql.connect(
            host=str(url.host),
            port=int(url.port or 3306),
            user=str(url.username),
            password=str(url.password),
            database=str(url.database),
        )
        return _DisconnectAfterCommit(connection, trigger)

    return create_engine("mysql+pymysql://", creator=connect, poolclass=NullPool)


def _repo(engine: Engine) -> _ExtractionLedgerRepository:
    return _ExtractionLedgerRepository(engine, initial_checkpoint_date=IDENTITY.business_date)


def test_two_workers_race_and_only_winner_may_start_source_work(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    barrier = Barrier(2)

    def acquire(owner: str):
        barrier.wait(timeout=5)
        return _repo(mysql_engine).acquire_unit(IDENTITY, owner, timedelta(minutes=5), NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        leases = tuple(pool.map(acquire, ("worker-a", "worker-b")))

    winners = tuple(lease for lease in leases if lease is not None)
    assert len(winners) == 1
    assert winners[0].fencing_token == 1
    source_calls: list[int] = []
    service = ExtractionLedgerService(
        lambda: _repo(mysql_engine),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )
    result = service.run_source(
        winners[0], "race-run", NOW, lambda attempt_id: source_calls.append(attempt_id)
    )
    assert result is None
    assert len(source_calls) == 1


def test_expired_lease_increments_fence_and_rejects_losing_worker(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    old = repository.acquire_unit(IDENTITY, "worker-old", timedelta(seconds=1), NOW)
    assert old is not None
    fresh = repository.acquire_unit(
        IDENTITY, "worker-new", timedelta(minutes=5), NOW + timedelta(seconds=2)
    )
    assert fresh is not None and fresh.fencing_token == 2
    with pytest.raises(LeaseLostError):
        repository.start_attempt(old, "run-old", NOW + timedelta(seconds=2))


def test_renewal_preserves_fence_and_old_fence_cannot_renew(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    old = repository.acquire_unit(IDENTITY, "worker-old", timedelta(seconds=1), NOW)
    assert old is not None
    renewed = repository.renew_unit(old, timedelta(minutes=5), NOW + timedelta(milliseconds=500))
    assert renewed.fencing_token == old.fencing_token
    assert renewed.expires_at == NOW + timedelta(minutes=5, milliseconds=500)

    fresh = repository.acquire_unit(
        IDENTITY, "worker-new", timedelta(minutes=5), renewed.expires_at + timedelta(seconds=1)
    )
    assert fresh is not None
    with pytest.raises(LeaseLostError):
        repository.renew_unit(renewed, timedelta(minutes=5), fresh.expires_at)


def test_fresh_unit_has_explicit_no_recovery_evidence_action(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)

    action = repository.recover_unit(
        IDENTITY,
        "worker",
        timedelta(minutes=5),
        lambda _identity: pytest.fail("fresh recovery must not verify a package"),
        NOW,
    )

    assert action is RecoveryAction.NO_RECOVERY_EVIDENCE


def test_recovery_inspection_never_reports_absence_for_durable_publication_evidence(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "inspection-evidence", NOW)
    repository.reserve_publication_candidate(
        lease, attempt, PublicationReservation("inspection-evidence.partial"), NOW
    )
    repository.record_publication_evidence(
        lease,
        attempt,
        NOW,
        orphan=OrphanIdentity("inspection-evidence.partial", 42, 84),
    )

    assert repository.inspect_recovery(IDENTITY) is RecoveryAction.RECOVERY_REQUIRED

    repository.record_publication_evidence(
        lease,
        attempt,
        NOW,
        package=PackageEvidence(
            "card_order2.v1/inst-001/2026-09-23/inspection-evidence",
            "a" * 64,
            NOW,
        ),
    )

    assert repository.inspect_recovery(IDENTITY) is RecoveryAction.RECOVERY_REQUIRED


def test_reservation_only_blocks_recovery_but_is_never_claimable(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "reservation-only", NOW)
    repository.reserve_publication_candidate(
        lease, attempt, PublicationReservation("reservation-only.partial"), NOW
    )
    repository.record_attempt(
        lease, attempt, AttemptOutcome.failed("PUBLICATION_INDETERMINATE"), NOW
    )

    assert repository.inspect_recovery(IDENTITY) is RecoveryAction.RECOVERY_REQUIRED
    assert repository.claim_orphans("reconciler", 1, timedelta(minutes=5), NOW) == ()
    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT orphan_candidate_name,orphan_volume_id,orphan_object_id,orphan_state "
                "FROM smartbi_extraction_attempt WHERE attempt_id=:attempt"
            ),
            {"attempt": attempt},
        ).one()
    assert row == ("reservation-only.partial", None, None, "pending")


def test_new_fence_takes_over_exact_bound_running_orphan_for_claim(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    old = repository.acquire_unit(IDENTITY, "old-worker", timedelta(seconds=1), NOW)
    assert old is not None
    attempt = repository.start_attempt(old, "lost-after-bind", NOW)
    reservation = PublicationReservation("lost-after-bind.partial")
    orphan = OrphanIdentity("lost-after-bind.partial", 42, 84)
    repository.reserve_publication_candidate(old, attempt, reservation, NOW)
    repository.record_publication_evidence(old, attempt, NOW, orphan=orphan)
    takeover_at = NOW + timedelta(seconds=2)

    with pytest.raises(LeaseLostError):
        repository.record_attempt(
            old,
            attempt,
            AttemptOutcome.failed("PUBLICATION_INDETERMINATE", orphan=orphan),
            takeover_at,
        )

    action = repository.recover_unit(
        IDENTITY,
        "new-worker",
        timedelta(minutes=5),
        lambda _identity: pytest.fail("bound orphan recovery must not inspect a final package"),
        takeover_at,
    )
    claims = repository.claim_orphans("reconciler", 1, timedelta(minutes=5), takeover_at)

    assert action is RecoveryAction.RECOVERY_REQUIRED
    assert len(claims) == 1
    assert claims[0].attempt_id == attempt
    assert claims[0].identity == orphan
    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT status,fencing_token,safe_error_code FROM smartbi_extraction_attempt "
                "WHERE attempt_id=:attempt"
            ),
            {"attempt": attempt},
        ).one()
    assert row == ("failed", old.fencing_token, "PUBLICATION_INDETERMINATE")


def test_unknown_reservation_commit_is_inspected_and_blocks_source_reentry(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "unknown-reservation", NOW)
    reservation = PublicationReservation("unknown-reservation.partial")
    lost = False

    class LoseAfterReservation(_ExtractionLedgerRepository):
        def reserve_publication_candidate(self, *args: object, **kwargs: object) -> None:
            nonlocal lost
            super().reserve_publication_candidate(*args, **kwargs)  # type: ignore[arg-type]
            if not lost:
                lost = True
                raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)

    service = ExtractionLedgerService(
        lambda: LoseAfterReservation(mysql_engine, initial_checkpoint_date=IDENTITY.business_date),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )
    service.reserve_publication_candidate(lease, attempt, reservation, NOW)

    assert lost
    assert repository.inspect_recovery(IDENTITY) is RecoveryAction.RECOVERY_REQUIRED


def test_unknown_exact_binding_commit_is_inspected_and_blocks_source_reentry(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "unknown-binding", NOW)
    reservation = PublicationReservation("unknown-binding.partial")
    orphan = OrphanIdentity("unknown-binding.partial", 42, 84)
    repository.reserve_publication_candidate(lease, attempt, reservation, NOW)
    lost = False

    class LoseAfterBinding(_ExtractionLedgerRepository):
        def record_publication_evidence(self, *args: object, **kwargs: object) -> None:
            nonlocal lost
            super().record_publication_evidence(*args, **kwargs)  # type: ignore[arg-type]
            if not lost:
                lost = True
                raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)

    service = ExtractionLedgerService(
        lambda: LoseAfterBinding(mysql_engine, initial_checkpoint_date=IDENTITY.business_date),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )
    service.record_publication_evidence(lease, attempt, NOW, orphan=orphan)

    assert lost
    assert repository.inspect_recovery(IDENTITY) is RecoveryAction.RECOVERY_REQUIRED


def test_attempts_are_append_only_and_idempotently_addressable(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    with mysql_engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM p0_campaign_unit").scalar_one() == 0
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    first = repository.start_attempt(lease, "run-01", NOW)
    assert repository.start_attempt(lease, "run-01", NOW) == first
    repository.record_attempt(lease, first, AttemptOutcome.failed("SOURCE_TIMEOUT"), NOW)
    second = repository.start_attempt(lease, "run-02", NOW + timedelta(seconds=1))
    assert second != first

    with mysql_engine.connect() as connection:
        rows = connection.execute(
            text("SELECT run_id, status FROM smartbi_extraction_attempt ORDER BY attempt_id")
        ).all()
    assert rows == [("run-01", "failed"), ("run-02", "running")]


def test_fixed_width_attempt_identity_preserves_original_boundary_metadata(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    identity = AttemptIdentity(
        "sbi2-" + "a" * 48,
        "r" * 64,
        2_147_483_647,
        6,
        AttemptKind.SOURCE,
    )

    repository.start_attempt(lease, identity, NOW)

    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT run_id,source_run_id,source_attempt,retry_ordinal,attempt_kind "
                "FROM smartbi_extraction_attempt"
            )
        ).one()
    assert row == (identity.durable_id, identity.source_run_id, 2_147_483_647, 6, "source")


def test_real_task5_orphan_persists_kind_and_routes_only_to_file_reclaimer(
    mysql_engine: Engine,
    migrated_schema: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.csv"
    values = ["synthetic"] * len(CARD_ORDER2_COLUMNS)
    source.write_bytes(
        (",".join(CARD_ORDER2_COLUMNS) + "\r\n" + ",".join(values) + "\r\n").encode("gb18030")
    )
    private = tmp_path / "private"
    evidence = canonicalize_gb18030_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=private
    )
    destination = tmp_path / "managed" / "data.csv"
    destination.parent.mkdir()
    monkeypatch.setattr(
        encoding_module,
        "_atomic_publish_no_replace",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("contaminated secret path")),
    )
    try:
        with pytest.raises(CsvConversionError) as caught:
            evidence.copy_canonical_to(destination)
    finally:
        evidence.close()
    orphan = _orphan(caught.value.orphan)
    assert orphan is not None
    assert orphan.kind is OrphanKind.RETAINED_COPY_FILE
    assert orphan.location is OrphanLocation.MANAGED_STAGING
    assert orphan.candidate_name.startswith(".cardbi-copy-")

    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "task5-orphan", NOW)
    repository.record_attempt(
        lease,
        attempt,
        AttemptOutcome.failed("PUBLICATION_INDETERMINATE", orphan=orphan),
        NOW,
    )
    service = ExtractionLedgerService(
        lambda: _repo(mysql_engine), max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    claim = service.claim_orphans("reconciler", 1, timedelta(minutes=5), NOW)[0]
    package_calls = 0
    retained_calls = 0

    class PackageReclaimer:
        def reclaim(self, *_args: object) -> OrphanReclaimDisposition:
            nonlocal package_calls
            package_calls += 1
            return OrphanReclaimDisposition.DELETED

    class RetainedReclaimer:
        def reclaim(self, identity: object, _token: str) -> RetainedCopyReclaimDisposition:
            nonlocal retained_calls
            retained_calls += 1
            assert getattr(identity, "staging_name").startswith(".cardbi-copy-")
            return RetainedCopyReclaimDisposition.INDETERMINATE

    assert not service.reclaim_orphan(
        claim,
        PackageReclaimer(),  # type: ignore[arg-type]
        NOW,
        retained_copy_reclaimer=RetainedReclaimer(),
    )
    assert package_calls == 0
    assert retained_calls == 1
    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT orphan_kind,orphan_location,orphan_state,orphan_failure_code "
                "FROM smartbi_extraction_attempt WHERE attempt_id=:a"
            ),
            {"a": attempt},
        ).one()
    assert row == ("retained_copy_file", "managed_staging", "failed", "ORPHAN_RETAINED")


def test_real_extractor_persists_every_package_guard_orphan_before_any_rerun(
    mysql_engine: Engine, migrated_schema: None, tmp_path: Path
) -> None:
    effects = tuple(PublicationEffect)
    runner_calls = 0
    roots = {name: tmp_path / name for name in ("raw", "staging", "temp")}
    for root in roots.values():
        root.mkdir()
    real_publisher = RawPackagePublisher(
        staging_root=roots["staging"], raw_root=roots["raw"], max_data_bytes=10_000_000
    )

    class Runner:
        def run(self, output: object, _timeout: float, *, launch_guard) -> object:
            with launch_guard() as record:
                record(LaunchIdentity("a" * 32, 12345))
            nonlocal runner_calls
            runner_calls += 1
            return _native_process(Path(str(output)), batch)

    for index, blocked_effect in enumerate(effects):
        institution = f"guard-{index:02d}"
        batch = BatchIdentity("card_order2.v1", institution, IDENTITY.business_date)
        request = ExtractionRequest(
            batch,
            f"guard-run-{index:02d}",
            1,
            {
                "source_alias": "card_order2.v1",
                "institution_id": institution,
                "start_date": "2026-09-23",
                "end_date": "2026-09-23",
            },
        )

        class BlockingPublisher:
            def inspect_candidate(self, *args: object, **kwargs: object) -> object:
                return real_publisher.inspect_candidate(*args, **kwargs)  # type: ignore[arg-type]

            def publish(self, *args: object, publication_guard: object, **kwargs: object) -> object:
                def guard(effect: PublicationEffect) -> None:
                    publication_guard(effect)  # type: ignore[operator]
                    if effect is blocked_effect:
                        raise LeaseLostError()

                return real_publisher.publish(  # type: ignore[arg-type]
                    *args, **kwargs, publication_guard=guard
                )

        settings = _native_settings(tmp_path, roots)
        extractor = SmartBiCliExtractor(
            settings=settings,
            profile_binding=_native_profile(settings),
            artifact_inspector=_native_inspector(settings),
            ledger=ExtractionLedgerService(
                lambda: _repo(mysql_engine),
                max_attempts=2,
                backoff_seconds=0,
                sleeper=lambda _: None,
            ),
            publisher=BlockingPublisher(),  # type: ignore[arg-type]
            clock=lambda: NOW,
            command_builder=lambda _request, _settings, output, _home: output,  # type: ignore[arg-type]
            runner_factory=lambda _home: Runner(),
        )

        before = runner_calls
        first = extractor.extract(request)
        second = extractor.extract(request)

        expected_first_code = (
            "SMARTBI_RECOVERY_REQUIRED"
            if blocked_effect
            in {PublicationEffect.ATOMIC_PUBLISH, PublicationEffect.FINAL_DURABILITY}
            else "SMARTBI_LEASE_LOST"
            if blocked_effect is PublicationEffect.CANDIDATE_CREATE
            else "PUBLICATION_INDETERMINATE"
        )
        assert first.safe_error_code == expected_first_code
        assert second.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
        assert runner_calls == before + 1
        with mysql_engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT a.status,a.orphan_candidate_name,a.orphan_kind,a.orphan_location "
                    "FROM smartbi_extraction_attempt a JOIN smartbi_extraction_unit u "
                    "ON u.unit_id=a.unit_id WHERE u.institution_id=:institution"
                ),
                {"institution": institution},
            ).one()
            expected_status = (
                "extracted"
                if blocked_effect
                in {PublicationEffect.ATOMIC_PUBLISH, PublicationEffect.FINAL_DURABILITY}
                else "running"
                if blocked_effect is PublicationEffect.CANDIDATE_CREATE
                else "failed"
            )
        assert row == (
            expected_status,
            f"guard-run-{index:02d}.partial",
            "raw_package_directory",
            "managed_staging",
        )


def test_existing_unregistered_candidate_is_reconciled_before_source_twice(
    mysql_engine: Engine, migrated_schema: None, tmp_path: Path
) -> None:
    roots = {name: tmp_path / name for name in ("raw", "staging", "temp")}
    for root in roots.values():
        root.mkdir()
    batch = BatchIdentity("card_order2.v1", "preexisting", IDENTITY.business_date)
    request = ExtractionRequest(
        batch,
        "legacy-run",
        1,
        {
            "source_alias": "card_order2.v1",
            "institution_id": "preexisting",
            "start_date": "2026-09-23",
            "end_date": "2026-09-23",
        },
    )
    candidate = (
        roots["staging"] / "card_order2.v1" / "preexisting" / "2026-09-23" / "legacy-run.partial"
    )
    candidate.mkdir(parents=True)
    marker = candidate / "legacy-marker"
    marker.write_bytes(b"preserve")
    runner_calls = 0

    class Runner:
        def run(self, *_args: object, launch_guard) -> object:
            with launch_guard() as record:
                record(LaunchIdentity("a" * 32, 12345))
            nonlocal runner_calls
            runner_calls += 1
            raise AssertionError("source runner must not be authorized")

    extractor = SmartBiCliExtractor(
        settings=_native_settings(tmp_path, roots),
        profile_binding=_native_profile(_native_settings(tmp_path, roots)),
        artifact_inspector=_native_inspector(_native_settings(tmp_path, roots)),
        ledger=ExtractionLedgerService(
            lambda: _repo(mysql_engine),
            max_attempts=2,
            backoff_seconds=0,
            sleeper=lambda _: None,
        ),
        publisher=RawPackagePublisher(
            staging_root=roots["staging"],
            raw_root=roots["raw"],
            max_data_bytes=10_000_000,
        ),
        clock=lambda: NOW,
        runner_factory=lambda _home: Runner(),
    )

    first = extractor.extract(request)
    second = extractor.extract(request)

    assert first.safe_error_code == "PUBLICATION_INDETERMINATE"
    assert second.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert runner_calls == 0
    assert marker.read_bytes() == b"preserve"
    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT status,orphan_candidate_name,orphan_volume_id,orphan_object_id,"
                "orphan_state FROM smartbi_extraction_attempt"
            )
        ).one()
    assert row[0] == "failed"
    assert row[1] == candidate.name
    assert row[2] is not None and row[2] > 0
    assert row[3] is not None and row[3] > 0
    assert row[4] == "pending"


def test_real_renewal_loss_after_binding_is_taken_over_and_claimed_without_rerun(
    mysql_engine: Engine, migrated_schema: None, tmp_path: Path
) -> None:
    roots = {name: tmp_path / name for name in ("raw", "staging", "temp")}
    for root in roots.values():
        root.mkdir()
    batch = BatchIdentity("card_order2.v1", "renewal-loss", IDENTITY.business_date)
    identity = UnitIdentity("card_order2.v1", "renewal-loss", IDENTITY.business_date)
    request = ExtractionRequest(
        batch,
        "renewal-loss-run",
        1,
        {
            "source_alias": "card_order2.v1",
            "institution_id": "renewal-loss",
            "start_date": "2026-09-23",
            "end_date": "2026-09-23",
        },
    )
    runner_calls = 0
    superseded = False
    takeover_at = NOW + timedelta(seconds=61)

    class SupersedeOnPostBindRenewal(_ExtractionLedgerRepository):
        def renew_unit(self, lease: Lease, duration: timedelta, now: datetime) -> Lease:
            nonlocal superseded
            with mysql_engine.connect() as connection:
                bound = bool(
                    connection.execute(
                        text(
                            "SELECT EXISTS(SELECT 1 FROM smartbi_extraction_attempt "
                            "WHERE unit_id=:unit AND status='running' "
                            "AND orphan_volume_id IS NOT NULL AND orphan_object_id IS NOT NULL)"
                        ),
                        {"unit": lease.unit_id},
                    ).scalar_one()
                )
            if bound and not superseded:
                superseded = True
                replacement = _repo(mysql_engine).acquire_unit(
                    lease.identity,
                    "superseding-worker",
                    timedelta(minutes=5),
                    takeover_at,
                )
                assert replacement is not None
                return super().renew_unit(lease, duration, takeover_at)
            return super().renew_unit(lease, duration, now)

    class Runner:
        def run(self, output: object, _timeout: float, *, launch_guard) -> object:
            with launch_guard() as record:
                record(LaunchIdentity("a" * 32, 12345))
            nonlocal runner_calls
            runner_calls += 1
            return _native_process(Path(str(output)), batch)

    extractor = SmartBiCliExtractor(
        settings=_native_settings(tmp_path, roots),
        profile_binding=_native_profile(_native_settings(tmp_path, roots)),
        artifact_inspector=_native_inspector(_native_settings(tmp_path, roots)),
        ledger=ExtractionLedgerService(
            lambda: SupersedeOnPostBindRenewal(
                mysql_engine, initial_checkpoint_date=IDENTITY.business_date
            ),
            max_attempts=2,
            backoff_seconds=0,
            sleeper=lambda _: None,
        ),
        publisher=RawPackagePublisher(
            staging_root=roots["staging"],
            raw_root=roots["raw"],
            max_data_bytes=10_000_000,
        ),
        clock=lambda: NOW,
        command_builder=lambda _request, _settings, output, _home: output,  # type: ignore[arg-type]
        runner_factory=lambda _home: Runner(),
    )

    first = extractor.extract(request)
    repository = _repo(mysql_engine)
    action = repository.recover_unit(
        identity,
        "superseding-worker",
        timedelta(minutes=5),
        lambda _identity: pytest.fail("bound orphan takeover must not inspect final package"),
        takeover_at + timedelta(seconds=1),
    )
    claims = repository.claim_orphans(
        "reconciler", 1, timedelta(minutes=5), takeover_at + timedelta(seconds=1)
    )

    assert first.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert superseded
    assert runner_calls == 1
    assert action is RecoveryAction.RECOVERY_REQUIRED
    assert len(claims) == 1
    assert claims[0].identity.candidate_name == "renewal-loss-run.partial"
    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT a.status,a.fencing_token,a.orphan_state,u.fencing_token "
                "FROM smartbi_extraction_attempt a JOIN smartbi_extraction_unit u "
                "ON u.unit_id=a.unit_id"
            )
        ).one()
    assert row[:3] == ("failed", 2, "claimed")
    assert row[3] > row[1]


def test_confirmed_candidate_identity_is_auditable_but_not_claimable(
    mysql_engine: Engine, migrated_schema: None, tmp_path: Path
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "confirmed-candidate", NOW)
    roots = {name: tmp_path / name for name in ("raw", "staging")}
    for root in roots.values():
        root.mkdir()
    source = tmp_path / "source.csv"
    request = ExtractionRequest(
        BatchIdentity(IDENTITY.source_resource_id, IDENTITY.institution_id, IDENTITY.business_date),
        "confirmed-candidate",
        1,
        {
            "source_alias": "card_order2.v1",
            "institution_id": IDENTITY.institution_id,
            "start_date": "2026-09-23",
            "end_date": "2026-09-23",
        },
    )
    _native_process(source, request.batch_identity)
    evidence = canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "private"
    )
    outcome = NormalizedExtractionResult(
        request.batch_identity,
        1,
        1,
        _native_inspector(_native_settings(tmp_path, roots)).inspect(),
        NOW + timedelta(days=30),
        NOW + timedelta(days=1),
    )
    publisher = RawPackagePublisher(
        staging_root=roots["staging"], raw_root=roots["raw"], max_data_bytes=10_000_000
    )
    try:
        published = publisher.publish(
            request,
            outcome,
            evidence,
            SafeExtractorMetadata(
                "card_order2.v1",
                "smartbi_cli",
                "test",
                "node-01",
                "confidential",
                "utf-8",
                NOW,
                NOW,
            ),
            artifact=outcome.artifact,
            capability=_native_capability(),
            candidate_reserver=lambda name: repository.reserve_publication_candidate(
                lease, attempt, PublicationReservation(name), NOW
            ),
            candidate_observer=lambda value: repository.record_publication_evidence(
                lease, attempt, NOW, orphan=_orphan(value)
            ),
            atomic_candidate_observer=lambda value: repository.record_publication_evidence(
                lease,
                attempt,
                NOW,
                package=PackageEvidence(
                    value.relative_directory, value.manifest.data_file_sha256, NOW, 1, 1, 1, 1
                ),
            ),
        )
    finally:
        evidence.close()
    package = PackageEvidence(
        published.relative_directory, published.manifest.data_file_sha256, NOW, 1, 1, 1, 1
    )
    repository.confirm_package(lease, attempt, package, NOW)

    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT orphan_candidate_name,orphan_volume_id,orphan_object_id,orphan_state "
                "FROM smartbi_extraction_attempt WHERE attempt_id=:attempt"
            ),
            {"attempt": attempt},
        ).one()
    assert row[0] == "confirmed-candidate.partial"
    assert row[1] is not None and row[2] is not None
    assert row[3] == "reclaimed"
    assert repository.claim_orphans("reconciler", 1, timedelta(minutes=5), NOW) == ()


def test_rename_then_error_is_recovered_from_real_ledger_without_source_rerun(
    mysql_engine: Engine,
    migrated_schema: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots = {name: tmp_path / name for name in ("raw", "staging", "temp")}
    for root in roots.values():
        root.mkdir()
    publisher = RawPackagePublisher(
        staging_root=roots["staging"], raw_root=roots["raw"], max_data_bytes=10_000_000
    )
    original_publish = package_module._publish_directory_no_replace
    rename_calls = 0

    def rename_then_error(*args: object) -> None:
        nonlocal rename_calls
        rename_calls += 1
        original_publish(*args)  # type: ignore[arg-type]
        raise OSError("contaminated rename outcome")

    monkeypatch.setattr(package_module, "_publish_directory_no_replace", rename_then_error)
    runner_calls = 0
    batch = BatchIdentity("card_order2.v1", "rename-error", IDENTITY.business_date)
    request = ExtractionRequest(
        batch,
        "rename-error-run",
        1,
        {
            "source_alias": "card_order2.v1",
            "institution_id": "rename-error",
            "start_date": "2026-09-23",
            "end_date": "2026-09-23",
        },
    )

    class Runner:
        def run(self, output: object, _timeout: float, *, launch_guard) -> object:
            with launch_guard() as record:
                record(LaunchIdentity("a" * 32, 12345))
            nonlocal runner_calls
            runner_calls += 1
            return _native_process(Path(str(output)), batch)

    extractor = SmartBiCliExtractor(
        settings=_native_settings(tmp_path, roots),
        profile_binding=_native_profile(_native_settings(tmp_path, roots)),
        artifact_inspector=_native_inspector(_native_settings(tmp_path, roots)),
        ledger=ExtractionLedgerService(
            lambda: _repo(mysql_engine),
            max_attempts=2,
            backoff_seconds=0,
            sleeper=lambda _: None,
        ),
        publisher=publisher,
        clock=lambda: NOW,
        command_builder=lambda _request, _settings, output, _home: output,  # type: ignore[arg-type]
        runner_factory=lambda _home: Runner(),
    )

    first = extractor.extract(request)
    second = extractor.extract(request)

    assert first.safe_error_code == "SMARTBI_RECOVERY_REQUIRED"
    assert second.status is ExtractionStatus.EXTRACTED
    assert runner_calls == 1
    assert rename_calls == 1
    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT status,package_candidate_identity,"
                "LOWER(HEX(package_candidate_sha256)),orphan_candidate_name "
                "FROM smartbi_extraction_attempt"
            )
        ).one()
    assert row[0] == "extracted"
    assert row[1].endswith("/rename-error-run")
    assert len(row[2]) == 64
    assert row[3] == "rename-error-run.partial"


def test_package_confirmation_and_checkpoint_are_atomic_and_immutable(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-01", NOW)
    package = PackageEvidence(
        "card_order2.v1/inst-001/2026-09-23/run-01",
        "a" * 64,
        NOW,
        7,
        7,
        7,
        7,
    )
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)
    repository.confirm_package(lease, attempt, package, NOW)
    repository.confirm_package(lease, attempt, package, NOW)
    with pytest.raises(PackageConflictError):
        repository.confirm_package(
            lease,
            attempt,
            PackageEvidence(package.relative_identity, "b" * 64, NOW),
            NOW,
        )

    with mysql_engine.connect() as connection:
        counts = connection.exec_driver_sql(
            "SELECT cli_row_count,cli_total_rows,parsed_row_count,manifest_raw_row_count "
            "FROM smartbi_package WHERE unit_id=%s",
            (lease.unit_id,),
        ).one()
        row = connection.execute(
            text(
                "SELECT u.status, p.relative_identity, c.confirmed_business_date "
                "FROM smartbi_extraction_unit u "
                "JOIN smartbi_package p ON p.unit_id=u.unit_id "
                "JOIN smartbi_extraction_checkpoint c "
                "ON c.source_resource_id=u.source_resource_id "
                "AND c.institution_id=u.institution_id"
            )
        ).one()
    assert counts == (7, 7, 7, 7)
    assert row == ("packaged", package.relative_identity, IDENTITY.business_date)


def test_operational_facts_are_derived_from_authoritative_ledger_rows(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    empty = repository.operational_facts(IDENTITY)
    assert empty.checkpoint_at is None
    assert empty.last_success_at is None
    assert empty.consecutive_transient_failures == 0

    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-success", NOW)
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-success", "a" * 64, NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)
    repository.confirm_package(lease, attempt, package, NOW)

    failed_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=1),
    )
    failed_at = NOW + timedelta(minutes=1)
    failed_lease = repository.acquire_unit(
        failed_identity, "worker", timedelta(minutes=5), failed_at
    )
    assert failed_lease is not None
    failed_attempt = repository.start_attempt(failed_lease, "run-failed", failed_at)
    repository.record_attempt(
        failed_lease,
        failed_attempt,
        AttemptOutcome.failed("SMARTBI_TIMEOUT"),
        failed_at,
    )

    terminal_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=2),
    )
    terminal_at = NOW + timedelta(minutes=2)
    terminal_lease = repository.acquire_unit(
        terminal_identity, "worker", timedelta(minutes=5), terminal_at
    )
    assert terminal_lease is not None
    terminal_attempt = repository.start_attempt(terminal_lease, "run-terminal", terminal_at)
    repository.record_attempt(
        terminal_lease,
        terminal_attempt,
        AttemptOutcome.failed("SMARTBI_SCHEMA_ERROR"),
        terminal_at,
    )

    latest_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=3),
    )
    latest_at = NOW + timedelta(minutes=3)
    latest_lease = repository.acquire_unit(
        latest_identity, "worker", timedelta(minutes=5), latest_at
    )
    assert latest_lease is not None
    latest_attempt = repository.start_attempt(latest_lease, "run-latest", latest_at)
    repository.record_attempt(
        latest_lease,
        latest_attempt,
        AttemptOutcome.failed("SMARTBI_CONNECTION_RESET"),
        latest_at,
    )

    facts = repository.operational_facts(IDENTITY)

    assert facts.checkpoint_at == NOW
    assert facts.last_success_at == NOW
    assert facts.consecutive_transient_failures == 1

    recovered_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=4),
    )
    recovered_at = NOW + timedelta(minutes=4)
    recovered_lease = repository.acquire_unit(
        recovered_identity, "worker", timedelta(minutes=5), recovered_at
    )
    assert recovered_lease is not None
    recovered_attempt = repository.start_attempt(recovered_lease, "run-recovered", recovered_at)
    recovered_package = PackageEvidence(
        "card_order2.v1/inst-001/2026-09-27/run-recovered", "b" * 64, recovered_at
    )
    repository.record_attempt(
        recovered_lease,
        recovered_attempt,
        AttemptOutcome.extracted(recovered_package),
        recovered_at,
    )

    assert repository.operational_facts(IDENTITY).consecutive_transient_failures == 0


def test_operational_facts_skip_running_attempt_and_reset_only_on_terminal_outcomes(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)

    for index, code in enumerate(
        ("SMARTBI_TIMEOUT", "SMARTBI_CONNECTION_RESET", "SMARTBI_SOURCE_UNAVAILABLE")
    ):
        observed_at = NOW + timedelta(minutes=index)
        identity = UnitIdentity(
            IDENTITY.source_resource_id,
            IDENTITY.institution_id,
            IDENTITY.business_date + timedelta(days=index),
        )
        lease = repository.acquire_unit(
            identity, f"failed-{index}", timedelta(minutes=5), observed_at
        )
        assert lease is not None
        attempt = repository.start_attempt(lease, f"failed-{index}", observed_at)
        repository.record_attempt(lease, attempt, AttemptOutcome.failed(code), observed_at)

    running_at = NOW + timedelta(minutes=3)
    running_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=3),
    )
    running_lease = repository.acquire_unit(
        running_identity, "running", timedelta(minutes=5), running_at
    )
    assert running_lease is not None
    repository.start_attempt(running_lease, "running", running_at)

    assert repository.operational_facts(IDENTITY).consecutive_transient_failures == 3

    success_at = NOW + timedelta(minutes=4)
    success_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=4),
    )
    success_lease = repository.acquire_unit(
        success_identity, "success", timedelta(minutes=5), success_at
    )
    assert success_lease is not None
    success_attempt = repository.start_attempt(success_lease, "success", success_at)
    repository.record_attempt(
        success_lease,
        success_attempt,
        AttemptOutcome.extracted(PackageEvidence("success/package", "c" * 64, success_at)),
        success_at,
    )
    assert repository.operational_facts(IDENTITY).consecutive_transient_failures == 0

    later_at = NOW + timedelta(minutes=5)
    later_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=5),
    )
    later_lease = repository.acquire_unit(later_identity, "later", timedelta(minutes=5), later_at)
    assert later_lease is not None
    later_attempt = repository.start_attempt(later_lease, "later", later_at)
    repository.record_attempt(
        later_lease,
        later_attempt,
        AttemptOutcome.failed("SMARTBI_TIMEOUT"),
        later_at,
    )
    terminal_at = NOW + timedelta(minutes=6)
    terminal_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=6),
    )
    terminal_lease = repository.acquire_unit(
        terminal_identity, "terminal", timedelta(minutes=5), terminal_at
    )
    assert terminal_lease is not None
    terminal_attempt = repository.start_attempt(terminal_lease, "terminal", terminal_at)
    repository.record_attempt(
        terminal_lease,
        terminal_attempt,
        AttemptOutcome.failed("SMARTBI_SCHEMA_ERROR"),
        terminal_at,
    )
    assert repository.operational_facts(IDENTITY).consecutive_transient_failures == 0


def test_recovery_uses_verified_package_without_source_runner(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-01", NOW)
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)
    verify_calls = 0

    def verify(relative_identity: str) -> PackageEvidence:
        nonlocal verify_calls
        verify_calls += 1
        assert relative_identity == package.relative_identity
        return package

    action = repository.recover_unit(
        IDENTITY, "worker-new", timedelta(minutes=5), verify, NOW + timedelta(minutes=6)
    )
    assert action is RecoveryAction.PACKAGE_CONFIRMED
    assert verify_calls == 1
    recovery_lease = repository.acquire_unit(
        IDENTITY, "worker-new", timedelta(minutes=5), NOW + timedelta(minutes=6)
    )
    assert recovery_lease is not None
    repository.acknowledge(recovery_lease, NOW + timedelta(minutes=6))
    assert (
        repository.recover_unit(
            IDENTITY,
            "worker-later",
            timedelta(minutes=5),
            verify,
            NOW + timedelta(minutes=12),
        )
        is RecoveryAction.ALREADY_ACKNOWLEDGED
    )
    assert verify_calls == 1


def test_failed_partial_orphan_is_recorded_but_never_published(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-01", NOW)
    repository.record_attempt(
        lease,
        attempt,
        AttemptOutcome.failed(
            "PACKAGE_WRITE_FAILED", orphan=OrphanIdentity("run-01.partial", 42, 84)
        ),
        NOW,
    )
    with mysql_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT a.status, a.orphan_candidate_name, a.orphan_volume_id, "
                "a.orphan_object_id, "
                "(SELECT COUNT(*) FROM smartbi_package) "
                "FROM smartbi_extraction_attempt a"
            )
        ).one()
    assert row == ("failed", "run-01.partial", 42, 84, 0)


def test_confirmation_rejects_an_attempt_from_another_unit(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    first = repository.acquire_unit(IDENTITY, "worker-a", timedelta(minutes=5), NOW)
    other_identity = UnitIdentity("card_order2.v1", "inst-002", IDENTITY.business_date)
    second = repository.acquire_unit(other_identity, "worker-b", timedelta(minutes=5), NOW)
    assert first is not None and second is not None
    wrong_attempt = repository.start_attempt(second, "run-other", NOW)
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)

    with pytest.raises(PackageConflictError):
        repository.confirm_package(first, wrong_attempt, package, NOW)


def test_recovery_rejects_verifier_evidence_for_a_different_identity(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-01", NOW)
    expected = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(expected), NOW)

    with pytest.raises(PackageConflictError):
        repository.recover_unit(
            IDENTITY,
            "worker-new",
            timedelta(minutes=5),
            lambda _identity: PackageEvidence(
                "card_order2.v1/inst-001/2026-09-23/replacement", "a" * 64, NOW
            ),
            NOW + timedelta(minutes=6),
        )


@pytest.mark.parametrize("state", ["packaged", "delivered", "acknowledged"])
def test_reacquired_confirmed_unit_never_authorizes_source_attempt(
    mysql_engine: Engine, migrated_schema: None, state: str
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-old", timedelta(seconds=1), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-01", NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(), NOW)
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)
    repository.confirm_package(lease, attempt, package, NOW)
    with mysql_engine.begin() as connection:
        connection.execute(
            text("UPDATE smartbi_extraction_unit SET status=:state WHERE unit_id=:unit_id"),
            {"state": state, "unit_id": lease.unit_id},
        )
    fresh = repository.acquire_unit(
        IDENTITY, "worker-new", timedelta(minutes=5), NOW + timedelta(seconds=2)
    )
    if state == "acknowledged":
        assert fresh is None
        return
    assert fresh is not None
    with pytest.raises(PackageConflictError):
        repository.start_attempt(fresh, "run-02", NOW + timedelta(seconds=2))


def test_ordinary_confirmation_rejects_extracted_attempt_from_previous_fence(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    old = repository.acquire_unit(IDENTITY, "worker-old", timedelta(seconds=1), NOW)
    assert old is not None
    attempt = repository.start_attempt(old, "run-01", NOW)
    repository.record_attempt(old, attempt, AttemptOutcome.extracted(), NOW)
    fresh = repository.acquire_unit(
        IDENTITY, "worker-new", timedelta(minutes=5), NOW + timedelta(seconds=2)
    )
    assert fresh is not None
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)

    with pytest.raises(PackageConflictError):
        repository.confirm_package(fresh, attempt, package, NOW + timedelta(seconds=2))


def test_losing_worker_cannot_mutate_or_recover_after_fence_changes(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    old = repository.acquire_unit(IDENTITY, "worker-old", timedelta(seconds=1), NOW)
    assert old is not None
    attempt = repository.start_attempt(old, "run-01", NOW)
    fresh = repository.acquire_unit(
        IDENTITY, "worker-new", timedelta(minutes=5), NOW + timedelta(seconds=2)
    )
    assert fresh is not None
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)

    with pytest.raises(LeaseLostError):
        repository.record_attempt(
            old, attempt, AttemptOutcome.failed("SOURCE_TIMEOUT"), NOW + timedelta(seconds=2)
        )
    with pytest.raises(LeaseLostError):
        repository.confirm_package(old, attempt, package, NOW + timedelta(seconds=2))
    with pytest.raises(LeaseLostError):
        repository.acknowledge(old, NOW + timedelta(seconds=2))
    with pytest.raises(LeaseLostError):
        repository.recover_unit(
            IDENTITY,
            "worker-old",
            timedelta(minutes=5),
            lambda _identity: package,
            NOW + timedelta(seconds=2),
        )


def test_orphan_claim_is_bounded_and_rejects_replacement_identity(
    mysql_engine: Engine, migrated_schema: None, tmp_path: Path
) -> None:
    repository = _repo(mysql_engine)
    for index in range(3):
        identity = UnitIdentity("card_order2.v1", f"inst-{index}", IDENTITY.business_date)
        lease = repository.acquire_unit(identity, f"worker-{index}", timedelta(minutes=5), NOW)
        assert lease is not None
        attempt = repository.start_attempt(lease, f"run-{index}", NOW)
        repository.record_attempt(
            lease,
            attempt,
            AttemptOutcome.failed(
                "PACKAGE_WRITE_FAILED",
                orphan=OrphanIdentity(f"run-{index}.partial", 42, 100 + index),
            ),
            NOW,
        )

    claims = repository.claim_orphans("reconciler", 2, timedelta(minutes=5), NOW)

    assert len(claims) == 2
    service = ExtractionLedgerService(
        lambda: _repo(mysql_engine), max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    assert not service.reclaim_orphan(
        claims[0],
        ManagedPackageOrphanReclaimer(tmp_path, max_scan_entries=10),
        NOW,
    )
    remaining = repository.claim_orphans(
        "reconciler-2", 100, timedelta(minutes=5), NOW + timedelta(minutes=6)
    )
    assert {claim.identity.object_id for claim in remaining} == {100, 101, 102}


def test_orphan_replacement_is_preserved_and_deleting_claim_is_recovered_after_crash(
    mysql_engine: Engine, migrated_schema: None, tmp_path: Path
) -> None:
    repository = _repo(mysql_engine)
    candidate = tmp_path / "run.partial"
    candidate.mkdir()
    original_stat = candidate.stat()
    identity = OrphanIdentity(candidate.name, original_stat.st_dev, original_stat.st_ino)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "orphan-run", NOW)
    repository.record_attempt(
        lease,
        attempt,
        AttemptOutcome.failed("PACKAGE_WRITE_FAILED", orphan=identity),
        NOW,
    )
    claim = repository.claim_orphans("reconciler", 1, timedelta(minutes=5), NOW)[0]

    # Simulate a crash after durable deletion authorization but before touching the filesystem.
    assert repository.begin_orphan_deletion(claim, NOW) == identity
    assert (
        repository.claim_orphans("too-early", 1, timedelta(minutes=5), NOW + timedelta(minutes=4))
        == ()
    )
    recovered = repository.claim_orphans(
        "restarted", 1, timedelta(minutes=5), NOW + timedelta(minutes=6)
    )[0]
    assert recovered.token != claim.token

    original = tmp_path / "original.partial"
    candidate.rename(original)
    candidate.mkdir()

    service = ExtractionLedgerService(
        lambda: _repo(mysql_engine), max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    assert not service.reclaim_orphan(
        recovered,
        ManagedPackageOrphanReclaimer(tmp_path, max_scan_entries=10),
        NOW + timedelta(minutes=6),
    )
    assert candidate.is_dir()
    with mysql_engine.connect() as connection:
        state, code = connection.execute(
            text(
                "SELECT orphan_state,orphan_failure_code FROM smartbi_extraction_attempt "
                "WHERE attempt_id=:attempt"
            ),
            {"attempt": attempt},
        ).one()
    assert (state, code) == ("failed", "ORPHAN_REPLACED")


def test_orphan_claim_and_deleted_completion_recover_unknown_commits(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "unknown-orphan", NOW)
    orphan = OrphanIdentity("unknown.partial", 42, 84)
    repository.record_attempt(
        lease,
        attempt,
        AttemptOutcome.failed("PACKAGE_WRITE_FAILED", orphan=orphan),
        NOW,
    )
    claim_lost = False
    completion_lost = False

    class LoseOrphanCommits(_ExtractionLedgerRepository):
        def claim_orphans(self, *args: object, **kwargs: object) -> tuple[OrphanClaim, ...]:
            nonlocal claim_lost
            claims = super().claim_orphans(*args, **kwargs)  # type: ignore[arg-type]
            if not claim_lost:
                claim_lost = True
                raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)
            return claims

        def complete_orphan_deletion(self, *args: object, **kwargs: object) -> None:
            nonlocal completion_lost
            super().complete_orphan_deletion(*args, **kwargs)  # type: ignore[arg-type]
            if not completion_lost:
                completion_lost = True
                raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)

    class DeletedReclaimer:
        def reclaim(
            self, identity: PackageOrphanIdentity, claim_token: str
        ) -> OrphanReclaimDisposition:
            assert identity == PackageOrphanIdentity("unknown.partial", 42, 84)
            assert len(claim_token) == 32
            return OrphanReclaimDisposition.DELETED

    service = ExtractionLedgerService(
        lambda: LoseOrphanCommits(mysql_engine, initial_checkpoint_date=IDENTITY.business_date),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )

    claim = service.claim_orphans("reconciler", 1, timedelta(minutes=5), NOW)[0]
    assert service.reclaim_orphan(claim, DeletedReclaimer(), NOW)
    with mysql_engine.connect() as connection:
        assert (
            connection.execute(
                text(
                    "SELECT orphan_state FROM smartbi_extraction_attempt WHERE attempt_id=:attempt"
                ),
                {"attempt": attempt},
            ).scalar_one()
            == "reclaimed"
        )


def test_arbitrary_orphan_delete_callable_is_never_invoked(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "closed-reclaimer", NOW)
    repository.record_attempt(
        lease,
        attempt,
        AttemptOutcome.failed(
            "PACKAGE_WRITE_FAILED", orphan=OrphanIdentity("closed.partial", 42, 84)
        ),
        NOW,
    )
    claim = repository.claim_orphans("reconciler", 1, timedelta(minutes=5), NOW)[0]
    calls = 0

    def arbitrary_delete(_identity: OrphanIdentity) -> bool:
        nonlocal calls
        calls += 1
        return True

    service = ExtractionLedgerService(
        lambda: _repo(mysql_engine), max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )

    assert not service.reclaim_orphan(claim, arbitrary_delete, NOW)  # type: ignore[arg-type]
    assert calls == 0
    with mysql_engine.connect() as connection:
        state = connection.execute(
            text(
                "SELECT orphan_state,orphan_failure_code FROM smartbi_extraction_attempt "
                "WHERE attempt_id=:attempt"
            ),
            {"attempt": attempt},
        ).one()
    assert state == ("failed", "ORPHAN_DELETE_FAILED")


def test_old_fence_run_id_never_reauthorizes_source_callback(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    service = ExtractionLedgerService(
        lambda: _repo(mysql_engine), max_attempts=2, backoff_seconds=0, sleeper=lambda _: None
    )
    old = service.acquire_unit(IDENTITY, "worker-old", timedelta(seconds=1), NOW)
    assert old is not None
    source_calls = 0

    def runner(_attempt_id: int) -> None:
        nonlocal source_calls
        source_calls += 1

    service.run_source(old, "stable-run", NOW, runner)
    fresh = service.acquire_unit(
        IDENTITY, "worker-new", timedelta(minutes=5), NOW + timedelta(seconds=2)
    )
    assert fresh is not None
    with pytest.raises(LeaseLostError):
        service.run_source(fresh, "stable-run", NOW + timedelta(seconds=2), runner)
    assert source_calls == 1


def test_checkpoint_requires_declared_initial_baseline(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _ExtractionLedgerRepository(mysql_engine, initial_checkpoint_date=date(2026, 9, 1))
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-01", NOW)
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)

    with pytest.raises(PackageConflictError):
        repository.confirm_package(lease, attempt, package, NOW)

    with mysql_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_checkpoint"
            ).scalar_one()
            == 0
        )
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM smartbi_package").scalar_one() == 0


def test_post_commit_connection_loss_is_resolved_from_durable_evidence(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-01", NOW)
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)
    lost = False

    class LoseAfterCommit(_ExtractionLedgerRepository):
        def confirm_package(self, *args: object, **kwargs: object) -> None:
            nonlocal lost
            super().confirm_package(*args, **kwargs)  # type: ignore[arg-type]
            if not lost:
                lost = True
                raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)

    service = ExtractionLedgerService(
        lambda: LoseAfterCommit(mysql_engine, initial_checkpoint_date=IDENTITY.business_date),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )
    service.confirm_package(lease, attempt, package, NOW)
    assert repository.inspect_package_confirmation(IDENTITY, package)


def test_delayed_confirmation_inspection_survives_later_checkpoint_advance(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    first = repository.acquire_unit(IDENTITY, "first", timedelta(minutes=5), NOW)
    assert first is not None
    first_attempt = repository.start_attempt(first, "first-run", NOW)
    first_package = PackageEvidence("first/package", "a" * 64, NOW)
    repository.record_attempt(first, first_attempt, AttemptOutcome.extracted(first_package), NOW)
    repository.confirm_package(first, first_attempt, first_package, NOW)

    later_identity = UnitIdentity(
        IDENTITY.source_resource_id,
        IDENTITY.institution_id,
        IDENTITY.business_date + timedelta(days=1),
    )
    later = repository.acquire_unit(later_identity, "later", timedelta(minutes=5), NOW)
    assert later is not None
    later_attempt = repository.start_attempt(later, "later-run", NOW)
    later_package = PackageEvidence("later/package", "b" * 64, NOW)
    repository.record_attempt(later, later_attempt, AttemptOutcome.extracted(later_package), NOW)
    repository.confirm_package(later, later_attempt, later_package, NOW)

    assert repository.inspect_package_confirmation(IDENTITY, first_package)


def test_precommit_connection_loss_retries_boundedly(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "run-01", NOW)
    package = PackageEvidence("card_order2.v1/inst-001/2026-09-23/run-01", "a" * 64, NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)
    calls = 0

    class LoseBeforeCommit(_ExtractionLedgerRepository):
        def confirm_package(self, *args: object, **kwargs: object) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)
            super().confirm_package(*args, **kwargs)  # type: ignore[arg-type]

    service = ExtractionLedgerService(
        lambda: LoseBeforeCommit(mysql_engine, initial_checkpoint_date=IDENTITY.business_date),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )
    service.confirm_package(lease, attempt, package, NOW)
    assert calls == 2


def test_actual_post_commit_disconnect_recovers_confirm_then_ack_without_source(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "disconnect-run", NOW)
    package = PackageEvidence("disconnect/package", "d" * 64, NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)
    source_calls = 0

    confirm_engine = _post_commit_disconnect_engine(mysql_engine)
    confirm_service = ExtractionLedgerService(
        lambda: _ExtractionLedgerRepository(
            confirm_engine, initial_checkpoint_date=IDENTITY.business_date
        ),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )
    confirm_service.confirm_package(lease, attempt, package, NOW)
    confirm_engine.dispose()

    ack_engine = _post_commit_disconnect_engine(mysql_engine)
    ack_service = ExtractionLedgerService(
        lambda: _ExtractionLedgerRepository(
            ack_engine, initial_checkpoint_date=IDENTITY.business_date
        ),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )
    ack_service.acknowledge(lease, NOW)
    ack_engine.dispose()

    assert source_calls == 0
    with mysql_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT status FROM smartbi_extraction_unit WHERE unit_id=:unit"),
                {"unit": lease.unit_id},
            ).scalar_one()
            == "acknowledged"
        )


def test_new_worker_process_recovers_after_rename_without_source_callback(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker-a", timedelta(seconds=1), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "process-run", NOW)
    package = PackageEvidence("process/package", "e" * 64, NOW)
    repository.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)
    script = """
from datetime import date, datetime, timedelta, timezone
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from cardbi.config.database import DatabaseRole, DatabaseSettings, create_mysql_url
from cardbi.connector.smartbi.ledger import _ExtractionLedgerRepository, PackageEvidence, UnitIdentity
settings = DatabaseSettings.from_env(DatabaseRole.TEST)
engine = create_engine(create_mysql_url(settings), poolclass=NullPool)
repo = _ExtractionLedgerRepository(engine, initial_checkpoint_date=date(2026, 9, 23))
identity = UnitIdentity('card_order2.v1', 'inst-001', date(2026, 9, 23))
now = datetime(2026, 9, 23, 1, 30, 2, tzinfo=timezone.utc)
expected = PackageEvidence('process/package', 'e' * 64, now)
action = repo.recover_unit(identity, 'worker-b', timedelta(minutes=5), lambda value: expected, now)
print(action.value)
engine.dispose()
"""

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[3],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "package_confirmed"
    assert repository.inspect_package_confirmation(IDENTITY, package)


def test_named_lease_operation_recovers_post_commit_connection_loss(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    lost = False

    class LoseLeaseAfterCommit(_ExtractionLedgerRepository):
        def acquire_unit(self, *args: object, **kwargs: object) -> Lease | None:
            nonlocal lost
            lease = super().acquire_unit(*args, **kwargs)  # type: ignore[arg-type]
            if not lost:
                lost = True
                raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)
            return lease

    service = ExtractionLedgerService(
        lambda: LoseLeaseAfterCommit(mysql_engine, initial_checkpoint_date=IDENTITY.business_date),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )

    lease = service.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)

    assert lease is not None
    assert lease.fencing_token == 1


def test_named_record_operation_recovers_post_commit_connection_loss(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    lease = repository.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    assert lease is not None
    attempt = repository.start_attempt(lease, "record-run", NOW)
    package = PackageEvidence("record/package", "c" * 64, NOW)
    lost = False

    class LoseRecordAfterCommit(_ExtractionLedgerRepository):
        def record_attempt(self, *args: object, **kwargs: object) -> None:
            nonlocal lost
            super().record_attempt(*args, **kwargs)  # type: ignore[arg-type]
            if not lost:
                lost = True
                raise SafePersistenceError(PersistenceErrorCode.CONNECTION_LOST)

    service = ExtractionLedgerService(
        lambda: LoseRecordAfterCommit(mysql_engine, initial_checkpoint_date=IDENTITY.business_date),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=lambda _: None,
    )

    service.record_attempt(lease, attempt, AttemptOutcome.extracted(package), NOW)

    with mysql_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT status FROM smartbi_extraction_attempt WHERE attempt_id=:attempt"),
                {"attempt": attempt},
            ).scalar_one()
            == "extracted"
        )


def test_database_errors_are_translated_without_sql_or_parameters(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    service = ExtractionLedgerService(
        lambda: _repo(mysql_engine),
        max_attempts=1,
        backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )

    class FailingRepository(_ExtractionLedgerRepository):
        def acquire_unit(self, *args: object, **kwargs: object) -> Lease | None:
            raise DBAPIError(
                "SELECT :password",
                {"password": SYNTHETIC_CREDENTIAL_13},
                OperationalError(1142, "denied secret-value"),
                False,
            )

    service = ExtractionLedgerService(
        lambda: FailingRepository(mysql_engine, initial_checkpoint_date=IDENTITY.business_date),
        max_attempts=1,
        backoff_seconds=0,
        sleeper=lambda _seconds: None,
    )

    with pytest.raises(SafePersistenceError) as error:
        service.acquire_unit(IDENTITY, "worker", timedelta(minutes=5), NOW)
    rendered = f"{error.value!s} {error.value!r}"
    assert (
        rendered
        == "persistence.permission SafePersistenceError(code=<PersistenceErrorCode.PERMISSION: 'permission'>)"
    )
    assert "secret-value" not in rendered


def test_real_lock_timeout_rolls_back_and_retries_boundedly(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    repository = _repo(mysql_engine)
    seed = repository.acquire_unit(IDENTITY, "seed", timedelta(seconds=1), NOW)
    assert seed is not None
    retry_seen = Event()
    retry_engine = create_engine(mysql_engine.url, poolclass=NullPool)

    @event.listens_for(retry_engine, "connect")
    def set_short_lock_wait(dbapi_connection: object, _record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("SET SESSION innodb_lock_wait_timeout=1")
        cursor.close()

    blocker = mysql_engine.connect()
    transaction = blocker.begin()
    blocker.execute(
        text("SELECT unit_id FROM smartbi_extraction_unit WHERE unit_id=:u FOR UPDATE"),
        {"u": seed.unit_id},
    )

    def release(_seconds: float) -> None:
        retry_seen.set()
        transaction.commit()

    service = ExtractionLedgerService(
        lambda: _ExtractionLedgerRepository(
            retry_engine, initial_checkpoint_date=IDENTITY.business_date
        ),
        max_attempts=2,
        backoff_seconds=0,
        sleeper=release,
    )
    try:
        lease = service.acquire_unit(
            IDENTITY, "worker", timedelta(minutes=5), NOW + timedelta(seconds=2)
        )
    finally:
        if transaction.is_active:
            transaction.rollback()
        blocker.close()
        retry_engine.dispose()

    assert retry_seen.is_set()
    assert lease is not None


def test_real_deadlock_rolls_back_whole_transaction_and_retries(
    mysql_engine: Engine, migrated_schema: None
) -> None:
    with mysql_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO smartbi_extraction_unit "
                "(source_resource_id,institution_id,business_date,status,fencing_token,"
                "created_at_utc,updated_at_utc) VALUES "
                "('deadlock-a','institution','2026-09-23','pending',0,:n,:n),"
                "('deadlock-b','institution','2026-09-23','pending',0,:n,:n)"
            ),
            {"n": NOW.replace(tzinfo=None)},
        )
        unit_ids = tuple(
            connection.execute(
                text(
                    "SELECT unit_id FROM smartbi_extraction_unit "
                    "WHERE source_resource_id LIKE 'deadlock-%' ORDER BY source_resource_id"
                )
            ).scalars()
        )
    barrier = Barrier(2)
    retry_count = 0

    def worker(order: tuple[int, int]) -> object:
        attempts = 0

        class DeadlockingAcquireRepository(_ExtractionLedgerRepository):
            def acquire_unit(self, *args: object, **kwargs: object) -> Lease | None:
                nonlocal attempts
                attempts += 1
                with mysql_engine.begin() as connection:
                    connection.execute(
                        text(
                            "SELECT unit_id FROM smartbi_extraction_unit "
                            "WHERE unit_id=:u FOR UPDATE"
                        ),
                        {"u": order[0]},
                    )
                    if attempts == 1:
                        barrier.wait(timeout=5)
                    connection.execute(
                        text(
                            "SELECT unit_id FROM smartbi_extraction_unit "
                            "WHERE unit_id=:u FOR UPDATE"
                        ),
                        {"u": order[1]},
                    )
                    connection.execute(
                        text(
                            "UPDATE smartbi_extraction_unit SET fencing_token=fencing_token+1 "
                            "WHERE unit_id IN (:first,:second)"
                        ),
                        {"first": order[0], "second": order[1]},
                    )
                return Lease(order[0], IDENTITY, "deadlock", attempts, NOW + timedelta(minutes=1))

        def count_retry(_seconds: float) -> None:
            nonlocal retry_count
            retry_count += 1

        result = ExtractionLedgerService(
            lambda: DeadlockingAcquireRepository(
                mysql_engine, initial_checkpoint_date=IDENTITY.business_date
            ),
            max_attempts=2,
            backoff_seconds=0,
            sleeper=count_retry,
        ).acquire_unit(IDENTITY, "deadlock", timedelta(minutes=1), NOW)
        assert result is not None
        return result.fencing_token

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(worker, (unit_ids, tuple(reversed(unit_ids)))))

    assert sorted(results) == [1, 2]
    assert retry_count == 1
    with mysql_engine.connect() as connection:
        tokens = tuple(
            connection.execute(
                text(
                    "SELECT fencing_token FROM smartbi_extraction_unit "
                    "WHERE unit_id IN (:first,:second) ORDER BY unit_id"
                ),
                {"first": unit_ids[0], "second": unit_ids[1]},
            ).scalars()
        )
    assert tokens == (2, 2)
