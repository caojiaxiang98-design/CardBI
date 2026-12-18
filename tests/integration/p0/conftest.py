"""P0 recovery fixtures confined to the disposable loopback MySQL schema.

Reuse the existing migration/definer fixtures without registering their runtime
role fixtures: every connection here is cardbi_test@% on 127.0.0.1:3307.
"""

from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.pool import NullPool

from cardbi.config.database import DatabaseRole
from cardbi.connector.models import ExtractionRequest
from cardbi.connector.smartbi.ledger import (
    ExtractionLedgerService,
    _ExtractionLedgerRepository,
)
from cardbi.connector.smartbi.package import RawPackagePublisher
from cardbi.connector.smartbi.service import BoundedRetryPolicy, SmartBiCliExtractor
from cardbi.ingestion.card_order2.pipeline import ingest_verified_card_order2
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMN_INDEX
from cardbi.ingestion.raw_verifier import verify_raw_package
from cardbi.p0.contract import build_round3_manifest
from cardbi.p0.coordinator import P0Coordinator
from cardbi.p0.repository import P0CampaignRepository, P0ExecutionIntent
from cardbi.p0.readiness import P0ReadinessReport, P0ReadinessCensus
from cardbi.p0.binding import P0CapabilityBinding
from cardbi.p0.profile_evidence import observe_profile_binding
from cardbi.persistence.mapping import InputCommitAttemptMetadata, build_input_commit_command
from cardbi.persistence.repository import MySqlInputCommitRepository
from tests.integration.mysql.conftest import (
    _PRODUCTION_CREATE_DEFINER,
    _drop_round_1b_tables,
    mysql_test_url,
)
from tests.integration.mysql.test_p0_campaign import _delete_p0_evidence
from tests.integration.smartbi.harness import AdapterHarness


def _migrate_test_schema(engine: Engine, *, install: bool) -> None:
    """Use the existing exact definer rewrite on one validated DDL connection."""
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT DATABASE(),CURRENT_USER()").one() == (
            "cardbi_test",
            "cardbi_test@%",
        )
        connection.commit()

        def test_definer(_connection, _cursor, statement, parameters, _context, _many):
            return (
                _PRODUCTION_CREATE_DEFINER.sub(r"\1DEFINER=CURRENT_USER", statement, count=1),
                parameters,
            )

        event.listen(connection, "before_cursor_execute", test_definer, retval=True)
        config = Config(str(Path(__file__).resolve().parents[3] / "alembic.ini"))
        config.attributes["connection"] = connection
        try:
            if install:
                _drop_round_1b_tables(connection)
                command.upgrade(config, "20261013_10")
            else:
                _delete_p0_evidence(connection)
                connection.commit()
                command.downgrade(config, "base")
                _drop_round_1b_tables(connection)
            connection.commit()
        finally:
            event.remove(connection, "before_cursor_execute", test_definer)


@pytest.fixture(scope="module")
def p0_recovery_engine() -> Generator[Engine]:
    url = mysql_test_url(DatabaseRole.TEST)
    if (url.host, url.port, url.database, url.username) != (
        "127.0.0.1",
        3307,
        "cardbi_test",
        "cardbi_test",
    ):
        raise RuntimeError("P0 recovery requires the dedicated loopback test endpoint")
    engine = create_engine(
        url,
        poolclass=NullPool,
        isolation_level="READ COMMITTED",
        connect_args={"connect_timeout": 5, "read_timeout": 30, "write_timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def configure_session(dbapi_connection: Any, _record: Any) -> None:
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SET SESSION time_zone='+00:00'")
            cursor.execute("SET SESSION innodb_lock_wait_timeout=5")
            cursor.execute(
                "SET SESSION sql_mode='STRICT_ALL_TABLES,ERROR_FOR_DIVISION_BY_ZERO,"
                "NO_ZERO_DATE,NO_ZERO_IN_DATE,NO_ENGINE_SUBSTITUTION'"
            )

    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT DATABASE(),CURRENT_USER()").one() == (
                "cardbi_test",
                "cardbi_test@%",
            )
        _migrate_test_schema(engine, install=True)
        try:
            yield engine
        finally:
            _migrate_test_schema(engine, install=False)
    finally:
        engine.dispose()


@pytest.fixture
def p0_recovery_schema(p0_recovery_engine: Engine) -> Generator[None]:
    # Migration is once per file session; each case still has a fresh empty data
    # set and FK-ordered teardown, including interrupted input-commit evidence.
    with p0_recovery_engine.begin() as connection:
        _delete_p0_evidence(connection)
        assert (
            connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == "20261013_10"
        )
    try:
        yield
    finally:
        with p0_recovery_engine.begin() as connection:
            _delete_p0_evidence(connection)


class RecoveryClock:
    def __init__(self) -> None:
        self._offset = timedelta(0)
        self._lock = Lock()

    def __call__(self) -> datetime:
        with self._lock:
            return datetime.now(UTC) + self._offset

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._offset += timedelta(seconds=seconds)


@dataclass(frozen=True, slots=True)
class EffectCounts:
    durable_attempts: int
    contained_children: int
    fake_cli_invocations: int


class P0RecoveryHarness(AdapterHarness):
    """Actual extractor/runner/ledger with only the executable replaced by a fake."""

    max_attempts = 1

    def __init__(self, root: Path, engine: Engine) -> None:
        super().__init__(root, engine)
        self._clock = RecoveryClock()
        self.manifest = build_round3_manifest()
        self.repository = P0CampaignRepository(engine, clock=self._clock)
        self.children: list[Any] = []
        self._children_lock = Lock()
        self.managed_binding = observe_profile_binding(
            self._profile_binding(),
            P0CapabilityBinding(
                self.capability.profile_id,
                self.capability.sha256,
                "cli-existing-encrypted-profile-v1",
                "5" * 64,
                "6" * 64,
                "managed-service",
            ),
        )

    def approve(self) -> None:
        self.repository.register(self.manifest)
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CALL record_p0_managed_node_approval(" + ",".join(["%s"] * 15) + ")",
                (
                    "6" * 64,
                    self.manifest.campaign_id,
                    self.manifest.manifest_sha256,
                    "7" * 64,
                    "8" * 64,
                    self._settings.executable_sha256,
                    self._settings.approved_tool_version,
                    *self.managed_binding.mapping().values(),
                    "p0.test.operator",
                    connection.exec_driver_sql("SELECT UTC_TIMESTAMP(6)").scalar_one(),
                ),
            ).close()

    def intent(self) -> P0ExecutionIntent:
        return self.repository.create_intent(
            self.manifest.campaign_id,
            self.manifest.manifest_sha256,
            cli_artifact_sha256=self._settings.executable_sha256,
            cli_version=self._settings.approved_tool_version,
            managed_binding=self.managed_binding,
        )

    def extractor(self, scenario: str = "valid", *, ledger: Any = None) -> SmartBiCliExtractor:
        self._scenario = scenario
        extractor = SmartBiCliExtractor(
            settings=self._settings,
            profile_binding=self._profile_binding(),
            artifact_inspector=self._artifact_inspector(),
            ledger=ledger or self._ledger(),
            publisher=RawPackagePublisher(
                staging_root=self.staging, raw_root=self.raw, max_data_bytes=1_000_000
            ),
            package_verifier=self._verify_for_service,
            retry_policy=BoundedRetryPolicy(1, ()),
            clock=self._clock,
            runner_factory=self._runner,
        )
        extractor._runner_factory = lambda binding: self._runner(binding, extractor)
        return extractor

    def coordinator(self, extractor: Any = None) -> P0Coordinator:
        harness = self

        class ReadinessBoundary:
            """Offline fixture decision; real readiness has separate SQL/TLS tests."""

            def check(self, manifest, *, renewed=False):
                with harness.repository._engine.connect() as connection:
                    row = connection.exec_driver_sql(
                        "SELECT LOWER(HEX(approval_token)),LOWER(HEX(attestation_sha256)),"
                        "LOWER(HEX(readiness_sha256)) FROM p0_managed_node_approval "
                        "WHERE campaign_id=%s ORDER BY created_at_utc DESC,approval_token DESC LIMIT 1",
                        (manifest.campaign_id,),
                    ).one_or_none()
                return P0ReadinessReport(
                    bool(row),
                    row[2] if row else "0" * 64,
                    row[1] if row else "0" * 64,
                    (),
                    14,
                    P0ReadinessCensus(14, 0, 0, 0, 0, 0),
                    row[0] if row else None,
                    harness.managed_binding if row else None,
                    2 if row else None,
                )

        return P0Coordinator(
            manifest=self.manifest,
            repository=self.repository,
            extractor=extractor or self.extractor(),
            settings=self._settings,
            readiness=ReadinessBoundary(),
            input_repository=self.repository,
        )

    def request(self, intent: P0ExecutionIntent) -> ExtractionRequest:
        unit = self.manifest.units[intent.ordinal - 1]
        return ExtractionRequest(
            unit.batch_identity, intent.intent_token, 1, unit.source_parameters
        )

    def ledger(self, factory: Callable[[], _ExtractionLedgerRepository]) -> ExtractionLedgerService:
        # Database retries may inspect the same commit. The extractor's actual
        # source retry policy above is structurally fixed at one, with no delay.
        return ExtractionLedgerService(
            factory, max_attempts=2, backoff_seconds=0, sleeper=lambda _seconds: None
        )

    def _launch_fake(self, argv: tuple[str, ...], **kwargs: Any) -> Any:
        child = super()._launch_fake(argv, **kwargs)
        with self._children_lock:
            self.children.append(child)
        return child

    def counts(self) -> EffectCounts:
        with self.engine.connect() as connection:
            attempts = connection.exec_driver_sql(
                "SELECT COUNT(*) FROM smartbi_extraction_attempt WHERE attempt_kind='source'"
            ).scalar_one()
        with self._children_lock:
            children = len(self.children)
        return EffectCounts(int(attempts), children, self._invocations())

    def commit_package(self, relative: str) -> str:
        verified = verify_raw_package(self.raw / relative, 1, 1_000_000)
        ingestion = ingest_verified_card_order2(verified)
        command = build_input_commit_command(
            ingestion,
            verified,
            CARD_ORDER2_COLUMN_INDEX,
            InputCommitAttemptMetadata(
                attempt_number=1,
                started_at=self._clock(),
                finished_at=self._clock(),
                source_alias="card_order2.v1",
                institution_alias="synthetic-institution",
            ),
        )
        with self.engine.connect() as connection:
            committed = MySqlInputCommitRepository(connection).commit(command)
        assert committed.input_version_id is not None
        return committed.input_version_id


@pytest.fixture
def p0_harness(
    tmp_path: Path, p0_recovery_engine: Engine, p0_recovery_schema: None
) -> Generator[P0RecoveryHarness]:
    harness = P0RecoveryHarness(tmp_path, p0_recovery_engine)
    try:
        yield harness
    finally:
        for child in harness.children:
            assert child.returncode is not None, "contained test child was not reaped"
            harness._assert_pid_gone(child.pid)
