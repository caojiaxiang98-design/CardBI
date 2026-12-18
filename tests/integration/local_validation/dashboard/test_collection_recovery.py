"""Collect-only until controller injects NEW temporary application-role engines.

No environment, root capability, DDL, grants, reset/cleanup, source or Worker
startup. Controller owns isolated l04 preparation and removal of new test objects.
"""

from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import Engine, inspect, select
from sqlalchemy.exc import DBAPIError

from cardbi.local_validation.contracts import LocalPolicy, LocalPlan, LocalReuseKey, LocalUnit
from cardbi.local_validation.control_repository import MySqlLocalControlRepository
from cardbi.local_validation.control_contracts import local_control_policy_sha256
from cardbi.local_validation.repository import MySqlLocalJobRepository, LocalRepositoryError
from cardbi.local_validation.report_builder import local_report_request_sha256
from cardbi.local_validation.schema import (
    local_job,
    local_plan,
    local_version_table,
    local_control_request,
)
from cardbi.local_validation.dashboard.collection import CollectionService
from cardbi.local_validation.dashboard.collection_contracts import (
    HealthBinding,
    HealthRecord,
    VerifiedBinding,
    local_spec,
    phase_key,
)
from cardbi.local_validation.dashboard.collection_health_repository import (
    MySqlHealthReads,
    MySqlHealthWriter,
)
from cardbi.local_validation.dashboard.collection_repository import (
    MySqlCollectionRepository,
    database_now,
)
from cardbi.local_validation.dashboard.collection_schema import (
    collection_metadata,
    local_collection_request as requests,
    local_collection_health as health,
)
from cardbi.local_validation.dashboard.contracts import (
    CollectionSpec,
    DashboardScope,
    CollectionState,
)
from cardbi.local_validation.dashboard.health import WorkerHealth, WorkerHealthPublisher
from tests.helpers.local_validation import principal, WINDOW

pytestmark = pytest.mark.integration
ROLES = (
    "cardbi_dashboard_control_test",
    "cardbi_dashboard_read_test",
    "cardbi_dashboard_worker_test",
)


@dataclass(frozen=True)
class CollectionNativeRoles:
    control: Engine
    read: Engine
    worker: Engine
    controller_created_roles: tuple[str, ...]


COLLECTION_NATIVE_ROLES = pytest.StashKey[CollectionNativeRoles]()


@pytest.fixture
def native_roles(request):
    if Path(request.module.__file__).resolve() != Path(__file__).resolve():
        raise RuntimeError("Collection recovery capability restricted to this native module")
    capability = request.config.stash.get(COLLECTION_NATIVE_ROLES, None)
    if capability is None:
        pytest.skip("Controller must inject NEW temporary roles and isolated l04; no fallback")
    if type(capability) is not CollectionNativeRoles or set(
        capability.controller_created_roles
    ) != set(ROLES):
        raise RuntimeError("New temporary role ownership attestation required")
    for name, engine in zip(
        ROLES, (capability.control, capability.read, capability.worker), strict=True
    ):
        url = engine.url
        if (url.host, url.port, url.database, url.username) != (
            "127.0.0.1",
            3307,
            "cardbi_test",
            name,
        ):
            raise RuntimeError("Collection native endpoint or role refused; root never accepted")
        with engine.connect() as connection:
            db, user, version = connection.exec_driver_sql(
                "SELECT DATABASE(), CURRENT_USER(), VERSION()"
            ).one()
            if (
                db != "cardbi_test"
                or user.split("@", 1)[0] != name
                or not version.startswith("8.4.")
            ):
                raise RuntimeError("Collection native identity refused")
    with capability.worker.connect() as connection:
        if not set(collection_metadata.tables) <= set(inspect(connection).get_table_names()):
            raise RuntimeError("Controller must prepare l04 schema")
        if (
            connection.execute(select(local_version_table.c.version_num)).scalar_one()
            != "20261026_l04"
        ):
            raise RuntimeError("Controller must provide exact l04 baseline")
        if any(
            connection.execute(select(table).limit(1)).first() is not None
            for table in (*collection_metadata.sorted_tables, local_job, local_control_request)
        ):
            raise RuntimeError(
                "Refusing retained collection/control/job evidence; controller isolates each test"
            )
    return capability  # deliberately no engine creation, cleanup, close or grants


def prepare(capability):
    with capability.worker.connect() as connection:
        now = database_now(connection)
    bound = HealthBinding(
        "synthetic-collection-worker",
        "synthetic-binding",
        "a" * 64,
        "b" * 64,
        "c" * 64,
        "d" * 64,
        "e" * 64,
        local_control_policy_sha256(LocalPolicy()),
        principal().institution_ids,
    )
    # Test-only fake precheck provider, never qualification/runtime acceptance.
    provider = SimpleNamespace(current=lambda: VerifiedBinding(bound, now))
    publisher = WorkerHealthPublisher(MySqlHealthWriter(capability.worker), provider)
    publisher.heartbeat(now)
    readiness = WorkerHealth(MySqlHealthReads(capability.read), provider)
    authority = SimpleNamespace(current_principal=lambda reference: principal())
    jobs = MySqlLocalJobRepository(capability.control)
    web = MySqlCollectionRepository(jobs, authority, readiness)
    worker_jobs = MySqlLocalJobRepository(capability.worker)
    worker = MySqlCollectionRepository(worker_jobs, authority, readiness)
    service = CollectionService(web)
    spec = CollectionSpec(DashboardScope(WINDOW, None, principal().institution_ids), True)
    return SimpleNamespace(
        spec=spec,
        now=now,
        bound=bound,
        provider=provider,
        publisher=publisher,
        readiness=readiness,
        authority=authority,
        jobs=jobs,
        web=web,
        worker_jobs=worker_jobs,
        worker=worker,
        service=service,
    )


def prepare_confirmation(capability):
    case = prepare(capability)
    status = case.service.submit(
        case.spec, principal(), "synthetic-collection-key", "synthetic-correlation"
    )
    previews = MySqlLocalControlRepository(
        capability.control, actor_authority=case.authority, job_repository=case.jobs
    )
    worker_previews = MySqlLocalControlRepository(
        capability.worker, actor_authority=case.authority, job_repository=case.worker_jobs
    )
    preview = previews.submit_preview(
        local_spec(case.spec),
        principal(),
        phase_key(status.request_id, "preview"),
        "synthetic-correlation",
    )
    with capability.worker.connect() as connection:
        now = database_now(connection)
    claim = worker_previews.claim_control("synthetic-collection-worker", now)
    assert claim is not None and claim.request_id == preview.request_id
    request = local_spec(case.spec)
    plan = LocalPlan(
        uuid4().hex,
        principal().actor_ref,
        request,
        local_report_request_sha256(request),
        "synthetic-coverage",
        case.bound.binding_generation,
        case.bound.artifact_sha256,
        case.bound.capability_sha256,
        LocalPolicy(),
        tuple(
            LocalUnit(
                uuid4().hex,
                LocalReuseKey(
                    key,
                    case.bound.binding_generation,
                    case.bound.artifact_sha256,
                    case.bound.capability_sha256,
                    "synthetic-parser",
                    "synthetic-dedup",
                ),
                i,
            )
            for i, key in enumerate(request.launch_keys)
        ),
        now,
        now + timedelta(seconds=600),
        sha256((status.request_id + "plan").encode()).hexdigest(),
    )
    worker_previews.finish_plan(claim, plan, None)
    case.publisher.heartbeat(now)
    owned = case.worker.claim(now)
    assert owned is not None
    case.worker.advance(
        owned, CollectionState.PLANNING, control_id=preview.request_id, plan_id=plan.plan_id
    )
    owned = case.worker.claim(now)
    assert owned is not None
    return case, status, plan, owned


def test_native_doubleclick_keeps_original_deadline(native_roles):
    case = prepare(native_roles)
    first = case.service.submit(case.spec, principal(), "synthetic-key", "synthetic-correlation")
    second = case.service.submit(case.spec, principal(), "synthetic-key", "synthetic-correlation")
    assert first == second and first.consent_expires_at - first.submitted_at == timedelta(
        seconds=600
    )
    with native_roles.read.connect() as connection:
        assert len(connection.execute(select(requests.c.request_id)).all()) == 1


def test_native_control_role_cannot_publish_health(native_roles):
    prepare(native_roles)
    with native_roles.control.connect() as connection:
        with pytest.raises(DBAPIError):
            connection.execute(health.update().values(ready=False, safe_error="SOURCE_INCOMPLETE"))
        connection.rollback()


def test_native_read_role_cannot_submit_collection(native_roles):
    case = prepare(native_roles)
    forbidden = MySqlCollectionRepository(
        MySqlLocalJobRepository(native_roles.read), case.authority, case.readiness
    )
    with pytest.raises(LocalRepositoryError):
        forbidden.submit(case.spec, principal(), "key", "corr")


def test_native_control_role_cannot_claim_worker_collection_lease(native_roles):
    case = prepare(native_roles)
    status = case.service.submit(case.spec, principal(), "key", "corr")
    with pytest.raises(LocalRepositoryError):
        case.web.claim(case.now)
    assert case.service.get(status.request_id, principal()).state is CollectionState.QUEUED


def test_native_stale_health_never_creates_request(native_roles):
    case = prepare(native_roles)
    old = case.now - timedelta(seconds=30)
    # Same generation; only an expired test heartbeat. Never call a CLI precheck.
    case.provider.current = lambda: VerifiedBinding(case.bound, old)
    with native_roles.worker.begin() as connection:
        connection.execute(
            health.update().values(
                verified_at_utc=old,
                heartbeat_at_utc=old,
                expires_at_utc=old + timedelta(seconds=15),
            )
        )
    with pytest.raises(LocalRepositoryError):
        case.service.submit(case.spec, principal(), "key", "corr")


def test_native_consent_deadline_inside_confirmation_transaction(native_roles):
    case, status, plan, claim = prepare_confirmation(native_roles)
    deadline = status.consent_expires_at
    # Injected server test clock crosses consent only at the locked TX decision.
    with native_roles.worker.begin() as connection:
        connection.execute(
            requests.update()
            .where(requests.c.request_id == status.request_id)
            .values(lease_expires_at_utc=deadline + timedelta(seconds=30))
        )
    MySqlHealthWriter(native_roles.worker).write(
        HealthRecord(case.bound, case.now, deadline, deadline + timedelta(seconds=15), True, None)
    )
    case.worker.clock = lambda connection: deadline
    with pytest.raises(LocalRepositoryError):
        case.worker.confirm(claim, plan, principal())
    with native_roles.read.connect() as connection:
        assert (
            connection.execute(
                select(local_job.c.job_id).where(local_job.c.plan_id == plan.plan_id)
            ).first()
            is None
        )
        assert (
            connection.execute(
                select(local_plan.c.confirmed_at_utc).where(local_plan.c.plan_id == plan.plan_id)
            ).scalar_one()
            is None
        )


def test_native_lost_acknowledgement_recovers_same_job_and_atomic_link(native_roles, monkeypatch):
    import pymysql

    case, status, plan, claim = prepare_confirmation(native_roles)
    original = native_roles.worker.dialect.do_commit
    fired = False

    def lose(connection):
        nonlocal fired
        original(connection)
        if not fired:
            fired = True
            raise pymysql.err.OperationalError(2013, "synthetic post-commit acknowledgement loss")

    monkeypatch.setattr(native_roles.worker.dialect, "do_commit", lose)
    confirmed = case.worker.confirm(claim, plan, principal())
    assert confirmed.job_id and fired
    with native_roles.read.connect() as connection:
        assert (
            connection.execute(
                select(requests.c.job_id).where(requests.c.request_id == status.request_id)
            ).scalar_one()
            == confirmed.job_id
        )
        assert (
            len(
                connection.execute(
                    select(local_job.c.job_id).where(local_job.c.plan_id == plan.plan_id)
                ).all()
            )
            == 1
        )


def test_native_revoked_actor_at_gate_creates_no_job(native_roles):
    from dataclasses import replace
    from cardbi.contracts.access import ApplicationRole

    case, _, plan, claim = prepare_confirmation(native_roles)
    calls = 0

    def actor(reference):
        nonlocal calls
        calls += 1
        return principal() if calls == 1 else replace(principal(), role=ApplicationRole.ANALYST)

    case.authority.current_principal = actor
    with pytest.raises(LocalRepositoryError):
        case.worker.confirm(claim, plan, principal())
    with native_roles.read.connect() as connection:
        assert (
            connection.execute(
                select(local_job.c.job_id).where(local_job.c.plan_id == plan.plan_id)
            ).first()
            is None
        )
