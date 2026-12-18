"""Pure authority-chain checks; no database or source execution."""

from dataclasses import replace
from datetime import timedelta
from importlib import import_module

import pytest

from tests.helpers.local_validation import NOW


def request():
    c = import_module("cardbi.local_validation.control_repository")
    return c._ControlEvent("r", "actor", "control_requested_preview", "r", None, "r", NOW)


def claim(n=1, at=NOW):
    c = import_module("cardbi.local_validation.control_repository")
    return c._ControlEvent(
        c._event_id("claim", "r", n), "worker", "control_claimed", "r", None, "r", at
    )


def test_chain_uses_contiguous_ordinals_not_uuid_or_timestamp_ties() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    r, first = request(), claim()
    second = claim(2, NOW + timedelta(seconds=30))
    chain = c._validate_chain((second, r, first), NOW + timedelta(seconds=30))
    assert chain.claim == second
    assert chain.claim_ordinal == 2
    assert chain.lease_expires_at_utc == NOW + timedelta(seconds=60)
    with pytest.raises(c.LocalRepositoryError):
        c._validate_chain((r, second), NOW + timedelta(seconds=30))
    with pytest.raises(c.LocalRepositoryError):
        c._validate_chain((r, first, replace(second, occurred_at_utc=NOW)), NOW)


def test_renewal_must_be_contiguous_same_owner_and_before_lease_expiry() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    r, first = request(), claim()
    renewal = c._ControlEvent(
        c._event_id("renew", first.event_id, 1),
        "worker",
        "control_renewed",
        first.event_id,
        None,
        "r",
        NOW + timedelta(seconds=20),
    )
    chain = c._validate_chain((renewal, first, r), NOW + timedelta(seconds=20))
    assert chain.lease_expires_at_utc == NOW + timedelta(seconds=50)
    assert chain.renew_ordinal == 1
    for bad in (
        replace(renewal, actor_ref="other"),
        replace(renewal, event_id=c._event_id("renew", first.event_id, 2)),
        replace(renewal, occurred_at_utc=NOW + timedelta(seconds=30)),
        replace(renewal, occurred_at_utc=NOW - timedelta(seconds=1)),
    ):
        with pytest.raises(c.LocalRepositoryError):
            c._validate_chain((r, first, bad), NOW + timedelta(seconds=30))


def test_terminal_identity_is_outcome_independent_and_blocks_later_renewal() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    r, first = request(), claim()
    terminal = c._ControlEvent(
        c._event_id("terminal", "r"),
        "worker",
        "control_failed",
        first.event_id,
        c.LocalErrorCode.SOURCE_FAILED,
        "r",
        NOW + timedelta(seconds=2),
    )
    assert c._validate_chain((r, first, terminal), NOW + timedelta(seconds=3)).terminal == terminal
    late = c._ControlEvent(
        c._event_id("renew", first.event_id, 1),
        "worker",
        "control_renewed",
        first.event_id,
        None,
        "r",
        NOW + timedelta(seconds=3),
    )
    with pytest.raises(c.LocalRepositoryError):
        c._validate_chain((r, first, terminal, late), NOW + timedelta(seconds=3))


def test_chain_exhaustion_observes_unknown_without_inventing_terminal() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    r, first = request(), claim()
    renewals = tuple(
        c._ControlEvent(
            c._event_id("renew", first.event_id, i),
            "worker",
            "control_renewed",
            first.event_id,
            None,
            "r",
            NOW + timedelta(seconds=i),
        )
        for i in range(1, 255)
    )
    chain = c._validate_chain((r, first, *renewals), NOW + timedelta(seconds=254))
    assert chain.exhausted and chain.terminal is None
    with pytest.raises(c.LocalRepositoryError):
        c._validate_chain(
            (r, first, *renewals, replace(r, event_id="unexpected")), NOW + timedelta(seconds=254)
        )


def test_chain_refuses_future_and_duplicate_event_evidence() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    r, first = request(), claim()
    for events in ((r, r), (r, replace(first, occurred_at_utc=NOW + timedelta(seconds=1)))):
        with pytest.raises(c.LocalRepositoryError):
            c._validate_chain(events, NOW)


def test_normalized_rows_roundtrip_exact_scope_filters_and_merchant_identity() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    from cardbi.local_validation.contracts import LocalReportSpec, LocalMerchantKey
    from tests.helpers.local_validation import WINDOW, AUB, SWIFTPASS, filters

    spec = LocalReportSpec(
        WINDOW,
        None,
        (AUB, SWIFTPASS),
        replace(filters(), card_types=("MC", "VISA")),
        (LocalMerchantKey(AUB, "0000123"),),
    )
    rows = c._selection_rows(spec)
    assert ("SCOPE_INSTITUTION", "INSTITUTION", AUB, "") in rows
    assert ("MERCHANT", "merchant", AUB, "0000123") in rows
    assert c._spec_from_rows(WINDOW, None, rows) == spec
    with pytest.raises(c.LocalRepositoryError):
        c._spec_from_rows(WINDOW, None, (*rows, ("FILTER", "arbitrary", "", "x")))


def test_option_rows_keep_composite_merchant_and_fail_whole_overflow() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    from cardbi.local_validation.contracts import (
        LocalDimension,
        LocalDimensionOption,
        LocalMerchantKey,
    )
    from tests.helpers.local_validation import AUB

    merchant = LocalDimensionOption(
        LocalDimension.MERCHANT, "0000123", LocalMerchantKey(AUB, "0000123")
    )
    assert c._option_rows((merchant, merchant)) == (("OPTION", "merchant", AUB, "0000123"),)
    options = tuple(LocalDimensionOption(LocalDimension.CARD_TYPE, str(i)) for i in range(10001))
    with pytest.raises(c.LocalRepositoryError) as error:
        c._option_rows(options)
    assert error.value.code is c.LocalErrorCode.LIMIT_EXCEEDED


def test_request_key_identity_excludes_payload_but_digest_detects_changes() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    from cardbi.local_validation.control_contracts import PreviewPayload
    from cardbi.local_validation.contracts import LocalReportSpec
    from tests.helpers.local_validation import WINDOW, AUB, SWIFTPASS, filters

    spec = LocalReportSpec(WINDOW, None, (AUB, SWIFTPASS), filters())
    assert c._payload_sha256(PreviewPayload(spec)) != c._payload_sha256(
        PreviewPayload(replace(spec, filters=replace(filters(), card_types=("VISA",))))
    )
    assert c._request_id("actor", "preview", "key") != c._request_id("other", "preview", "key")
    with pytest.raises(c.LocalRepositoryError):
        c._request_id("actor", "preview", "bad\nkey")


def test_expired_or_unknown_attempt_metadata_never_projects_in_flight_or_committed() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    from cardbi.local_validation.contracts import LocalAttemptState, LocalPolicy
    from cardbi.local_validation.control_contracts import CoverageState

    assert c._coverage_state(None, None, False, NOW, LocalPolicy()) is CoverageState.MISSING
    assert (
        c._coverage_state(NOW - timedelta(days=30), None, True, NOW, LocalPolicy())
        is CoverageState.EXPIRED
    )
    assert (
        c._coverage_state(NOW, LocalAttemptState.UNKNOWN, True, NOW, LocalPolicy())
        is CoverageState.BLOCKED
    )
    assert (
        c._coverage_state(None, LocalAttemptState.LAUNCHED, True, NOW, LocalPolicy())
        is CoverageState.IN_FLIGHT
    )


def test_closed_work_rejects_payload_subclass_with_extra_command_field() -> None:
    from cardbi.local_validation.control_contracts import PreviewPayload, LocalControlWork
    from cardbi.local_validation.contracts import LocalReportSpec
    from tests.helpers.local_validation import WINDOW, AUB, SWIFTPASS, filters
    from cardbi.contracts.report_input import SnapshotContractError
    from dataclasses import dataclass

    @dataclass(frozen=True, slots=True, repr=False)
    class Extended(PreviewPayload):
        command: str = "anything"

    spec = LocalReportSpec(WINDOW, None, (AUB, SWIFTPASS), filters())
    with pytest.raises(SnapshotContractError):
        LocalControlWork("r", "actor", Extended(spec), NOW, NOW + timedelta(seconds=600))


def test_result_stamps_must_bind_exact_frozen_plan_not_just_be_present() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    from cardbi.local_validation.control_contracts import local_control_policy_sha256
    from tests.integration.local_validation.conftest import synthetic_plan

    plan = synthetic_plan()
    header = dict(
        result_plan_id=plan.plan_id,
        result_complete=False,
        coverage_generation="synthetic-coverage",
        binding_generation="synthetic-binding",
        artifact_sha256="b" * 64,
        capability_sha256="c" * 64,
        policy_sha256=local_control_policy_sha256(plan.policy),
        checked_at_utc=plan.created_at_utc,
    )
    c._validate_result_stamp(header, plan)
    for key, bad in (
        ("result_plan_id", "other"),
        ("result_complete", 0),
        ("coverage_generation", "other"),
        ("binding_generation", "other"),
        ("artifact_sha256", "e" * 64),
        ("capability_sha256", "e" * 64),
        ("policy_sha256", "e" * 64),
        ("checked_at_utc", None),
    ):
        with pytest.raises(ValueError if key == "checked_at_utc" else c.LocalRepositoryError):
            c._validate_result_stamp(header | {key: bad}, plan)


def queued_job():
    from cardbi.local_validation.contracts import LocalJob, LocalJobState, LocalStage
    from tests.integration.local_validation.conftest import synthetic_plan

    plan = synthetic_plan()
    job = LocalJob(
        "job",
        plan.plan_id,
        plan.actor_ref,
        plan.request,
        plan.policy,
        LocalJobState.QUEUED,
        LocalStage.PREFLIGHT,
        plan.units,
        plan.created_at_utc,
    )
    return job, plan


def test_worker_discovery_and_rejection_require_authority_before_sql() -> None:
    from sqlalchemy import create_engine

    c = import_module("cardbi.local_validation.control_repository")
    engine = create_engine("mysql+pymysql://")
    repo = c.MySqlLocalControlRepository(engine)
    job, plan = queued_job()
    for operation in (
        lambda: repo.peek_queued_for_preflight(job.created_at_utc),
        lambda: repo.reject_unavailable_actor(job.job_id, plan.plan_sha256, job.created_at_utc),
    ):
        with pytest.raises(c.LocalRepositoryError) as error:
            operation()
        assert error.value.code is c.LocalErrorCode.UNAUTHORIZED
    engine.dispose()


@pytest.mark.parametrize("recovered", [False, True])
def test_worker_peek_uses_oldest_bounded_queue_and_existing_c_coverage(
    monkeypatch, recovered
) -> None:
    from contextlib import contextmanager
    from sqlalchemy import create_engine
    from sqlalchemy.dialects import mysql
    from tests.helpers.local_validation import principal

    c = import_module("cardbi.local_validation.control_repository")
    job, plan = queued_job()
    if recovered:
        from cardbi.local_validation.contracts import LocalAttempt, LocalAttemptState

        job = replace(
            job,
            units=tuple(
                replace(
                    unit,
                    attempt=LocalAttempt(
                        f"owned-{index}",
                        job.job_id,
                        unit.reuse_key,
                        1,
                        LocalAttemptState.PLANNED,
                        job.policy.timeout_seconds,
                        job.actor_ref,
                        job.created_at_utc,
                        prior_attempt_id=unit.prior_attempt_id,
                    ),
                )
                for index, unit in enumerate(job.units)
            ),
        )

    class Authority:
        def current_principal(self, actor_ref):
            raise AssertionError("Peek cannot require a valid actor to discover revoked owner")

    class Result:
        def scalar_one_or_none(self):
            return job.job_id

    class Connection:
        def execute(self, statement):
            sql = str(
                statement.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True})
            )
            assert "local_job.state = 'queued'" in sql and "local_job.stage = 'preflight'" in sql
            assert "ORDER BY local_job.created_at_utc, local_job.job_id" in sql
            assert "LIMIT 1" in sql
            return Result()

    connection = Connection()
    engine = create_engine("mysql+pymysql://")

    @contextmanager
    def connect():
        yield connection

    monkeypatch.setattr(engine, "connect", connect)
    repo = c.MySqlLocalControlRepository(engine, actor_authority=Authority())
    monkeypatch.setattr(repo._jobs, "_job", lambda *_: job)
    monkeypatch.setattr(repo._jobs, "_load_plan", lambda *_: plan)

    def queue_coverage(actual_connection, actual_plan):
        assert actual_connection is connection and actual_plan is plan
        return "e" * 64

    monkeypatch.setattr(repo._jobs, "_coverage", queue_coverage)
    value = repo.peek_queued_for_preflight(job.created_at_utc)
    assert value.job == job and value.plan == plan
    assert value.coverage_state_sha256 == "e" * 64
    assert value.job is job and value.plan is plan
    if recovered:
        assert tuple(unit.attempt.attempt_id for unit in value.job.units) == tuple(
            f"owned-{index}" for index in range(len(job.units))
        )
    assert principal().actor_ref == job.actor_ref
    engine.dispose()


@pytest.mark.parametrize(
    "authority_case", ["valid", "revoked_role", "revoked_scope", "missing", "wrong_actor"]
)
def test_worker_reject_rechecks_actual_authority_without_forged_principal(
    monkeypatch, authority_case
) -> None:
    from sqlalchemy import create_engine
    from cardbi.contracts.access import ApplicationRole
    from cardbi.local_validation.contracts import LocalJobState
    from tests.helpers.local_validation import principal

    c = import_module("cardbi.local_validation.control_repository")
    job, plan = queued_job()

    class Authority:
        def current_principal(self, actor_ref):
            assert actor_ref == job.actor_ref
            if authority_case == "missing":
                raise KeyError("synthetic missing actor")
            actor = principal()
            if authority_case == "revoked_role":
                return replace(actor, role=ApplicationRole.ANALYST)
            if authority_case == "revoked_scope":
                return replace(actor, institution_ids=(actor.institution_ids[0],))
            if authority_case == "wrong_actor":
                return replace(actor, actor_ref="other")
            return actor

    engine = create_engine("mysql+pymysql://")
    repo = c.MySqlLocalControlRepository(engine, actor_authority=Authority())
    connection = object()
    monkeypatch.setattr(repo._jobs, "_write", lambda operation, recover: operation(connection))
    monkeypatch.setattr(repo._jobs, "_job", lambda *_: job)
    monkeypatch.setattr(repo._jobs, "_load_plan", lambda *_: plan)

    def reject(actual_connection, job_id, actor_ref, plan_sha256, error, now):
        assert actual_connection is connection
        assert (job_id, actor_ref, plan_sha256, error) == (
            job.job_id,
            job.actor_ref,
            plan.plan_sha256,
            c.LocalErrorCode.UNAUTHORIZED,
        )
        assert authority_case != "valid", "Authorized actor reached privileged rejection"
        return replace(job, state=LocalJobState.FAILED, safe_error=c.LocalErrorCode.UNAUTHORIZED)

    monkeypatch.setattr(repo._jobs, "_reject_queued_preflight_tx", reject)
    if authority_case == "valid":
        with pytest.raises(c.LocalRepositoryError) as error:
            repo.reject_unavailable_actor(job.job_id, plan.plan_sha256, job.created_at_utc)
        assert error.value.code is c.LocalErrorCode.PLAN_STALE
    else:
        result = repo.reject_unavailable_actor(job.job_id, plan.plan_sha256, job.created_at_utc)
        assert (
            result.state is LocalJobState.FAILED
            and result.safe_error is c.LocalErrorCode.UNAUTHORIZED
        )
    engine.dispose()


@pytest.mark.parametrize(
    "state,reserved,receipt,expected",
    [
        ("cancelled", False, None, "missing"),
        ("failed", False, None, "missing"),
        ("failed", True, None, "blocked"),
        ("unknown", False, None, "blocked"),
        ("extracted", False, None, "blocked"),
        ("validated", True, None, "blocked"),
        ("failed", True, NOW, "committed"),
        ("cancelled", False, NOW - timedelta(days=30), "expired"),
    ],
)
def test_terminal_history_coverage_preserves_never_reserved_suffix_budget(
    state, reserved, receipt, expected
):
    c = import_module("cardbi.local_validation.control_repository")
    from cardbi.local_validation.contracts import LocalAttemptState, LocalPolicy
    from cardbi.local_validation.control_contracts import CoverageState

    assert c._coverage_state(
        receipt,
        LocalAttemptState(state),
        True,
        NOW,
        LocalPolicy(),
        active=False,
        reserved_at=NOW if reserved else None,
    ) is CoverageState(expected)


def test_absent_protected_history_never_becomes_new_budget() -> None:
    c = import_module("cardbi.local_validation.control_repository")
    from datetime import date
    from cardbi.contracts.report_input import BuildMode
    from cardbi.local_validation.contracts import LocalLaunchKey, LocalPolicy
    from cardbi.local_validation.control_contracts import CoverageState
    from tests.helpers.local_validation import AUB

    key = LocalLaunchKey(BuildMode.LOCAL_NONFORMAL, "card_order2.v1", AUB, date(2026, 8, 9))
    assert (
        c._coverage_state(None, None, False, NOW, LocalPolicy(), active=False, key=key)
        is CoverageState.BLOCKED
    )


@pytest.mark.parametrize(
    "reserved,with_receipt,expected",
    [(False, False, "missing"), (True, False, "blocked"), (True, True, "committed")],
)
def test_coverage_reads_last_inactive_attempt_and_keeps_its_trusted_target(
    monkeypatch, reserved, with_receipt, expected
):
    from contextlib import contextmanager
    from sqlalchemy import create_engine
    from sqlalchemy.dialects import mysql
    from cardbi.contracts.report_input import DateWindow
    from cardbi.local_validation.contracts import (
        LocalAttempt,
        LocalAttemptState,
        LocalInputReceipt,
        LocalReportSpec,
    )
    from cardbi.local_validation.control_contracts import CoverageState
    from tests.helpers.local_validation import principal

    c = import_module("cardbi.local_validation.control_repository")
    job, plan = queued_job()
    reuse = plan.units[0].reuse_key
    key = reuse.launch_key
    window = DateWindow(key.business_date, key.business_date)
    spec = LocalReportSpec(
        window,
        None,
        (key.institution_id,),
        replace(plan.request.filters, window=window, institution_ids=(key.institution_id,)),
    )
    attempt = LocalAttempt(
        "last",
        "prior-job",
        reuse,
        2,
        LocalAttemptState.CANCELLED,
        plan.policy.timeout_seconds,
        job.actor_ref,
        NOW,
        reserved_at_utc=NOW if reserved else None,
    )
    receipt = LocalInputReceipt(
        "receipt", "input", "last", reuse, "a" * 64, "b" * 64, "c" * 64, NOW, 0, 0, 0
    )

    class Result:
        def __init__(self, value):
            self.value = value

        def mappings(self):
            return self

        def first(self):
            return self.value

        def scalar_one_or_none(self):
            return self.value

    class Connection:
        def execute(self, statement):
            table = statement.get_final_froms()[0].name
            if table == "local_source_unit":
                return Result({"active_attempt_id": None, "generation": 2})
            if table == "local_input_version":
                return Result("input" if with_receipt else None)
            assert table == "local_source_attempt"
            sql = str(
                statement.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True})
            )
            assert "ORDER BY local_source_attempt.ordinal DESC" in sql and "LIMIT 1" in sql
            return Result("last")

    @contextmanager
    def connect():
        yield Connection()

    engine = create_engine("mysql+pymysql://")
    monkeypatch.setattr(engine, "connect", connect)
    repo = c.MySqlLocalControlRepository(engine, clock=lambda: NOW)

    def load_attempt(connection, identity):
        assert identity == "last"
        return attempt

    monkeypatch.setattr(repo._jobs, "_attempt", load_attempt)
    monkeypatch.setattr(repo._jobs, "_receipt", lambda *_: receipt)
    (unit,) = repo.coverage(spec, principal()).units
    assert unit.state is CoverageState(expected)
    assert unit.attempt_id == "last" and unit.job_id == "prior-job"
    assert unit.receipt == (receipt if with_receipt else None)
    engine.dispose()


@pytest.mark.parametrize(
    "owner,state,seal,expected",
    [
        ("own", "frozen", "sealed", "snapshot"),
        ("foreign", "frozen", "sealed", None),
        ("own", "frozen", "absent", None),
        ("own", "frozen", "mismatched", None),
        ("own", "published", "sealed", None),
        ("absent", None, "absent", None),
    ],
)
def test_worker_pointer_uses_shared_full_spec_identity_and_hides_foreign_content(
    monkeypatch, owner, state, seal, expected
):
    from contextlib import contextmanager
    from sqlalchemy import create_engine
    from cardbi.local_validation.report_builder import local_report_request_sha256
    from cardbi.reporting.reconciliation import local_report_identity
    from tests.helpers.local_validation import principal

    c = import_module("cardbi.local_validation.control_repository")
    job, plan = queued_job()
    report_id = local_report_identity(local_report_request_sha256(plan.request))

    class Authority:
        def current_principal(self, actor_ref):
            assert actor_ref == job.actor_ref
            return principal()

    class Result:
        def mappings(self):
            return self

        def first(self):
            if owner == "absent":
                return None
            return dict(
                snapshot_id="snapshot",
                revision=7,
                owner_actor_ref=job.actor_ref if owner == "own" else "other",
                snapshot_state=state,
                pointer_receipt_id="receipt" if seal != "absent" else None,
                snapshot_receipt_id=("other" if seal == "mismatched" else "receipt")
                if seal != "absent"
                else None,
                snapshot_report_id=report_id,
            )

    class Connection:
        def execute(self, statement):
            assert report_id in statement.compile().params.values()
            return Result()

    @contextmanager
    def connect():
        yield Connection()

    engine = create_engine("mysql+pymysql://")
    monkeypatch.setattr(engine, "connect", connect)
    repo = c.MySqlLocalControlRepository(engine, actor_authority=Authority())
    candidate = repo.report_pointer(plan.request, principal())
    assert candidate.snapshot_id == expected
    assert candidate.revision == (0 if owner == "absent" else 7)
    engine.dispose()


def test_worker_pointer_refuses_web_and_revoked_scope_before_sql() -> None:
    from sqlalchemy import create_engine
    from tests.helpers.local_validation import principal

    c = import_module("cardbi.local_validation.control_repository")
    _, plan = queued_job()
    engine = create_engine("mysql+pymysql://")
    repo = c.MySqlLocalControlRepository(engine)
    with pytest.raises(c.LocalRepositoryError) as error:
        repo.report_pointer(plan.request, principal())
    assert error.value.code is c.LocalErrorCode.UNAUTHORIZED

    class Revoked:
        def current_principal(self, actor_ref):
            return replace(principal(), institution_ids=(principal().institution_ids[0],))

    repo = c.MySqlLocalControlRepository(engine, actor_authority=Revoked())
    with pytest.raises(c.LocalRepositoryError) as error:
        repo.report_pointer(plan.request, principal())
    assert error.value.code is c.LocalErrorCode.UNAUTHORIZED
    engine.dispose()


def control_claim_case(monkeypatch, *, unavailable="role", mixed=True):
    """Real bounded claim/chain logic, with only SQL transport and actor lookup replaced."""
    from sqlalchemy import create_engine
    from cardbi.contracts.access import ApplicationRole
    from cardbi.local_validation.control_contracts import LocalControlWork, PreviewPayload
    from tests.helpers.local_validation import principal

    c = import_module("cardbi.local_validation.control_repository")
    _, plan = queued_job()
    actors = {
        "actor-a": replace(principal(), actor_ref="actor-a"),
        "actor-b": replace(principal(), actor_ref="actor-b"),
    }

    class Authority:
        def current_principal(self, actor_ref):
            if actor_ref == "actor-a":
                if unavailable == "lookup":
                    raise KeyError("synthetic missing owner")
                if unavailable == "authentication":
                    raise c.LocalRepositoryError(c.LocalErrorCode.AUTHENTICATION_REQUIRED)
                if unavailable == "contract_authentication":
                    from cardbi.contracts.report_input import SnapshotContractError

                    raise SnapshotContractError("UNAUTHORIZED")
                if unavailable == "role":
                    return replace(actors[actor_ref], role=ApplicationRole.ANALYST)
                if unavailable == "scope":
                    return replace(
                        actors[actor_ref], institution_ids=(actors[actor_ref].institution_ids[0],)
                    )
            return actors[actor_ref]

    engine = create_engine("mysql+pymysql://")
    repo = c.MySqlLocalControlRepository(engine, actor_authority=Authority(), clock=lambda: NOW)
    connection = object()
    identities = ("request-a", "request-b") if mixed else ("request-a",)
    events = [
        c._ControlEvent(
            identity,
            "actor-a" if index == 0 else "actor-b",
            "control_requested_preview",
            identity,
            None,
            identity,
            NOW - timedelta(seconds=2 - index),
        )
        for index, identity in enumerate(identities)
    ]
    works = {
        event.event_id: LocalControlWork(
            event.event_id,
            event.actor_ref,
            PreviewPayload(plan.request),
            event.occurred_at_utc,
            event.occurred_at_utc + timedelta(seconds=600),
        )
        for event in events
    }
    monkeypatch.setattr(repo._jobs, "_write", lambda operation, recover: operation(connection))
    monkeypatch.setattr(repo, "_pending", lambda _: identities)
    monkeypatch.setattr(
        repo,
        "_chain",
        lambda _, identity, now: c._validate_chain(
            tuple(event for event in events if event.correlation_id == identity), now
        ),
    )
    monkeypatch.setattr(repo, "_work", lambda _, chain: works[chain.request.event_id])

    def insert(actual_connection, event):
        assert actual_connection is connection
        events.append(event)

    monkeypatch.setattr(repo, "_insert_event", insert)
    source_allocations = []

    def forbidden_source_allocation(*args, **kwargs):
        source_allocations.append(True)
        pytest.fail("control pump attempted source/job allocation")

    monkeypatch.setattr(repo._jobs, "_allocate_attempt", forbidden_source_allocation)
    monkeypatch.setattr(repo._jobs, "reserve_launch", forbidden_source_allocation)
    return repo, events, source_allocations, engine


@pytest.mark.parametrize(
    "unavailable", ["role", "scope", "lookup", "authentication", "contract_authentication"]
)
def test_claim_control_skips_revoked_owner_and_claims_valid_owner(monkeypatch, unavailable):
    c = import_module("cardbi.local_validation.control_repository")
    repo, events, allocations, engine = control_claim_case(monkeypatch, unavailable=unavailable)
    try:
        claim = repo.claim_control("worker", NOW)
        assert claim.request_id == "request-b"
        assert claim.claim_event_id == c._event_id("claim", "request-b", 1)
        assert claim.lease_expires_at_utc == NOW + timedelta(seconds=30)
        assert [event.action for event in events if event.correlation_id == "request-a"] == [
            "control_requested_preview"
        ]
        assert [event.action for event in events if event.correlation_id == "request-b"] == [
            "control_requested_preview",
            "control_claimed",
        ]
        assert allocations == []
    finally:
        engine.dispose()


def test_claim_control_revoked_owner_alone_has_no_eligible_work(monkeypatch):
    repo, events, allocations, engine = control_claim_case(monkeypatch, mixed=False)
    try:
        assert repo.claim_control("worker", NOW) is None
        assert [event.action for event in events] == ["control_requested_preview"]
        assert allocations == []
    finally:
        engine.dispose()


def test_claim_control_missing_authority_still_refuses_before_sql(monkeypatch):
    from sqlalchemy import create_engine

    c = import_module("cardbi.local_validation.control_repository")
    engine = create_engine("mysql+pymysql://")
    repo = c.MySqlLocalControlRepository(engine)

    def forbidden(*args):
        pytest.fail("missing authority entered the SQL gate")

    monkeypatch.setattr(repo._jobs, "_write", forbidden)
    try:
        with pytest.raises(c.LocalRepositoryError) as error:
            repo.claim_control("worker", NOW)
        assert error.value.code is c.LocalErrorCode.UNAUTHORIZED
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "fault_site",
    [
        "authority_runtime",
        "authority_schema",
        "authority_sql",
        "authority_contract",
        "storage_lookup",
        "storage_sql",
        "storage_auth_code",
    ],
)
def test_claim_control_does_not_swallow_unrelated_authority_or_storage_faults(
    monkeypatch, fault_site
):
    from sqlalchemy.exc import OperationalError

    c = import_module("cardbi.local_validation.control_repository")
    repo, events, allocations, engine = control_claim_case(monkeypatch, unavailable="valid")
    if fault_site == "authority_schema":
        fault = c.LocalRepositoryError(c.LocalErrorCode.SCHEMA_DRIFT)
    elif fault_site in ("authority_sql", "storage_sql"):
        fault = OperationalError(None, None, RuntimeError("synthetic SQL fault"))
    elif fault_site == "authority_contract":
        from cardbi.contracts.report_input import SnapshotContractError

        fault = SnapshotContractError("INVALID_CONTRACT")
    elif fault_site == "storage_lookup":
        fault = KeyError("synthetic broken stored work")
    elif fault_site == "storage_auth_code":
        fault = c.LocalRepositoryError(c.LocalErrorCode.UNAUTHORIZED)
    else:
        fault = RuntimeError("synthetic authority failure")

    def fail(*args):
        raise fault

    if fault_site.startswith("authority"):
        monkeypatch.setattr(repo._authority, "current_principal", fail)
    elif fault_site == "storage_lookup":
        monkeypatch.setattr(repo, "_work", fail)
    else:
        monkeypatch.setattr(repo, "_authorize_work", fail)
    try:
        with pytest.raises(type(fault)) as caught:
            repo.claim_control("worker", NOW)
        assert caught.value is fault
        assert len(events) == 2 and allocations == []
    finally:
        engine.dispose()
