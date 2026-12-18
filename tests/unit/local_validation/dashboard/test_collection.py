"""Durable collection synthetic service/pump and real transaction-helper checks."""

from datetime import timedelta
from dataclasses import replace
import importlib
import importlib.util
from types import SimpleNamespace
from contextlib import contextmanager
from copy import deepcopy
import operator

import pytest

from cardbi.contracts.access import ApplicationRole
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.dashboard.contracts import CollectionSpec, DashboardScope
from tests.helpers.local_validation import NOW, WINDOW, principal


class MemoryRow(SimpleNamespace):
    def __iter__(self):
        return iter(self.__dict__.values())


class Rows:
    def __init__(self, rows=(), count=0):
        self.rows = list(rows)
        self.rowcount = count

    def mappings(self):
        return SimpleNamespace(
            first=lambda: self.rows[0] if self.rows else None,
            one=lambda: self.rows[0],
            all=lambda: self.rows,
        )

    def first(self):
        return MemoryRow(**self.rows[0]) if self.rows else None

    def one(self):
        return MemoryRow(**self.rows[0])

    def all(self):
        return [MemoryRow(**row) for row in self.rows]

    def scalar_one(self):
        return next(iter(self.rows[0].values()))

    def scalar_one_or_none(self):
        return self.scalar_one() if self.rows else None

    def scalars(self):
        return [next(iter(row.values())) for row in self.rows]


class SqlMemory:
    """SQLAlchemy expression boundary only; real repository operations run unchanged.

    This is not a MySQL constraint/role/isolation emulator or native evidence.
    """

    def __init__(self):
        from cardbi.local_validation.schema import local_metadata, QUEUE_GATE_ID
        from cardbi.local_validation.dashboard.collection_schema import collection_metadata

        self.tables = {name: [] for name in (*local_metadata.tables, *collection_metadata.tables)}
        self.tables["local_event"] = [dict(event_id=QUEUE_GATE_ID)]
        self.dialect = SimpleNamespace(name="mysql")
        self.now = NOW
        self.gate = False
        self.in_tx = False
        self.lost = False
        self.before_gate = None
        self.writes = []
        self.actor = principal()

    @contextmanager
    def begin(self):
        saved = deepcopy(self.tables)
        self.in_tx = True
        self.gate = False
        try:
            yield self
        except BaseException:
            self.tables = saved
            raise
        finally:
            self.in_tx = False
            self.gate = False
        if self.lost:
            from sqlalchemy.exc import DBAPIError

            self.lost = False
            raise DBAPIError("COMMIT", {}, Exception(2013, "synthetic lost acknowledgement"))

    @contextmanager
    def connect(self):
        yield self

    def value(self, expression, row):
        from sqlalchemy.sql.elements import (
            BindParameter,
            BinaryExpression,
            BooleanClauseList,
            Grouping,
            Null,
            True_,
            False_,
        )
        from sqlalchemy.sql.functions import Function
        from sqlalchemy.sql import operators

        if isinstance(expression, BindParameter):
            return expression.value
        if isinstance(expression, Null):
            return None
        if isinstance(expression, True_):
            return True
        if isinstance(expression, False_):
            return False
        if isinstance(expression, Grouping):
            return self.value(expression.element, row)
        if isinstance(expression, Function):
            return self.now
        if isinstance(expression, BooleanClauseList):
            values = [self.value(part, row) for part in expression.clauses]
            return all(values) if expression.operator is operator.and_ else any(values)
        if isinstance(expression, BinaryExpression):
            left, right = self.value(expression.left, row), self.value(expression.right, row)
            op = expression.operator
            if op is operators.in_op:
                return left in right
            if op is operators.not_in_op:
                return left not in right
            if op is operators.is_:
                return left is right
            if op is operators.is_not:
                return left is not right
            if left is None or right is None:
                return False
            return op(left, right)
        return row.get(expression.name)

    def execute(self, statement, parameters=None):
        from sqlalchemy import Select
        from sqlalchemy.sql.dml import Insert, Update

        if isinstance(statement, Select):
            tables = statement.get_final_froms()
            if not tables:
                return Rows([{"now": self.now}])
            table = tables[0]
            if table.name == "local_event" and statement._for_update_arg is not None:
                if self.before_gate:
                    callback = self.before_gate
                    self.before_gate = None
                    callback()
                self.gate = True
            rows = [
                row
                for row in self.tables.get(table.name, [])
                if statement.whereclause is None or self.value(statement.whereclause, row)
            ]
            for column in reversed(tuple(statement._order_by_clauses)):
                target = getattr(column, "element", column)
                rows.sort(
                    key=lambda row: row.get(target.name),
                    reverse=getattr(column, "modifier", None)
                    is __import__("sqlalchemy").sql.operators.desc_op,
                )
            if statement._limit_clause is not None:
                rows = rows[: statement._limit_clause.value]
            return Rows(
                [
                    {column.key: row.get(column.name) for column in statement.selected_columns}
                    for row in rows
                ]
            )
        assert isinstance(statement, (Insert, Update)), type(statement)
        assert self.in_tx and self.gate, (
            "Every collection/job write must be inside original queue gate"
        )
        table = statement.table
        raw = {
            getattr(key, "name", key): self.value(value, {})
            for key, value in (statement._values or {}).items()
        }
        self.writes.append((table.name, dict(raw)))
        if isinstance(statement, Insert):
            entries = parameters if isinstance(parameters, list) else [parameters or raw]
            for values in entries:
                row = {column.name: None for column in table.c}
                row.update(values)
                self.tables.setdefault(table.name, []).append(row)
            return Rows(count=len(entries))
        changed = 0
        for row in self.tables[table.name]:
            if statement.whereclause is None or self.value(statement.whereclause, row):
                row.update(raw)
                changed += 1
        return Rows(count=changed)

    def scalar(self, statement):
        return self.execute(statement).scalar_one_or_none()


def durable_case(monkeypatch):
    modules()
    from cardbi.local_validation import repository as jobs_module
    from cardbi.local_validation.dashboard import collection_contracts as c
    from cardbi.local_validation.dashboard.collection_repository import MySqlCollectionRepository
    from cardbi.local_validation.dashboard.collection_health_repository import MySqlHealthReads
    from cardbi.local_validation.dashboard.health import WorkerHealth
    from tests.unit.local_validation.dashboard.test_health import binding

    memory = SqlMemory()
    bound = binding()
    memory.tables["local_dashboard_worker_health"] = [
        dict(
            health_id=bound.health_id,
            worker_ref=bound.worker_ref,
            generation_sha256=bound.generation_sha256,
            source=bound.source,
            account_key=bound.account_key,
            **{
                field: getattr(bound, field)
                for field in (
                    "binding_generation",
                    "binding_sha256",
                    "schema_sha256",
                    "grants_sha256",
                    "artifact_sha256",
                    "capability_sha256",
                    "policy_sha256",
                )
            },
            verified_at_utc=NOW,
            heartbeat_at_utc=NOW,
            expires_at_utc=NOW + timedelta(seconds=15),
            ready=True,
            safe_error=None,
            observed_cli_version=None,
        )
    ]
    memory.tables["local_dashboard_health_institution"] = [
        dict(health_id=bound.health_id, institution_id=i) for i in bound.institution_ids
    ]
    provider = SimpleNamespace(current=lambda: c.VerifiedBinding(bound, NOW))
    readiness = WorkerHealth(MySqlHealthReads(memory), provider)
    authority = SimpleNamespace(current_principal=lambda reference: memory.actor)
    jobs = jobs_module.MySqlLocalJobRepository(memory)
    monkeypatch.setattr(jobs_module, "_now", lambda: memory.now)
    store = MySqlCollectionRepository(jobs, authority, readiness)
    return memory, jobs, store, readiness, authority, bound, provider


def planned_case(monkeypatch):
    memory, jobs, store, readiness, authority, bound, provider = durable_case(monkeypatch)
    from tests.integration.local_validation.conftest import synthetic_plan

    base = synthetic_plan()
    units = tuple(
        replace(
            unit,
            reuse_key=replace(
                unit.reuse_key,
                binding_generation=bound.binding_generation,
                artifact_sha256=bound.artifact_sha256,
                capability_sha256=bound.capability_sha256,
            ),
        )
        for unit in base.units
    )
    plan = replace(
        base,
        binding_generation=bound.binding_generation,
        artifact_sha256=bound.artifact_sha256,
        capability_sha256=bound.capability_sha256,
        units=units,
        created_at_utc=NOW,
        expires_at_utc=NOW + timedelta(seconds=600),
    )
    jobs.save_plan(plan)
    row = store.submit(spec(), principal(), "collection-key", "corr")
    claim = store.claim(NOW)
    store.advance(
        claim, modules().CollectionState.PLANNING, control_id="control", plan_id=plan.plan_id
    )
    from hashlib import sha256
    from cardbi.local_validation.control_repository import _payload_sha256
    from cardbi.local_validation.control_contracts import PreviewPayload
    from cardbi.local_validation.dashboard.collection_contracts import phase_key, local_spec

    memory.tables["local_control_request"] = [
        dict(
            request_id="control",
            kind="preview",
            actor_ref=principal().actor_ref,
            result_plan_id=plan.plan_id,
            idempotency_key_sha256=sha256(
                phase_key(row.request_id, "preview").encode()
            ).hexdigest(),
            payload_sha256=_payload_sha256(PreviewPayload(local_spec(spec()))),
        )
    ]
    memory.tables["local_control_value"] = [
        dict(
            request_id="control",
            row_kind="SCOPE_INSTITUTION",
            dimension="INSTITUTION",
            institution_id=i,
            value="",
        )
        for i in spec().scope.institution_ids
    ]
    return memory, jobs, store, readiness, authority, bound, provider, plan, row.request_id


def test_durable_doubleclick_keeps_one_request_original_deadline_and_body(monkeypatch):
    memory, _, store, _, _, _, _ = durable_case(monkeypatch)
    first = store.submit(spec(), principal(), "key", "corr")
    memory.now += timedelta(seconds=700)
    replay = store.submit(spec(), principal(), "key", "different-corr")
    assert replay == first and len(memory.tables["local_dashboard_collection_request"]) == 1
    assert replay.consent_expires_at == NOW + timedelta(seconds=600)
    with pytest.raises(LocalRepositoryError):
        store.submit(
            replace(
                spec(),
                scope=replace(spec().scope, institution_ids=spec().scope.institution_ids[:1]),
            ),
            principal(),
            "key",
            "corr",
        )


def test_status_get_uses_current_scope_not_stale_session_scope(monkeypatch):
    memory, _, store, _, _, _, _ = durable_case(monkeypatch)
    record = store.submit(spec(), principal(), "key", "corr")
    memory.actor = replace(principal(), institution_ids=principal().institution_ids[:1])
    with pytest.raises(LocalRepositoryError):
        store.get(record.request_id, principal())


def test_new_request_requires_health_locked_before_fresh_clock(monkeypatch):
    memory, _, store, _, _, _, _ = durable_case(monkeypatch)
    memory.before_gate = lambda: setattr(memory, "now", NOW + timedelta(seconds=16))
    with pytest.raises(LocalRepositoryError):
        store.submit(spec(), principal(), "key", "corr")
    assert memory.tables["local_dashboard_collection_request"] == []


def test_manual_confirmation_uses_shared_logic_and_original_key_after_expiry(monkeypatch):
    memory, jobs, _, _, _, _, _, plan, _ = planned_case(monkeypatch)
    first = jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "manual-key")
    memory.now += timedelta(seconds=700)
    replay = jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "manual-key")
    assert replay.job_id == first.job_id and len(memory.tables["local_job"]) == 1
    assert memory.tables["local_plan"][0]["confirmed_at_utc"] == NOW


def test_collection_confirmation_and_link_share_queue_gated_commit_and_recovery(monkeypatch):
    memory, jobs, store, _, _, _, _, plan, identity = planned_case(monkeypatch)
    claim = store.claim(NOW)
    memory.lost = True
    confirmed = store.confirm(claim, plan, principal())
    assert confirmed.job_id and len(memory.tables["local_job"]) == 1
    assert store.get(identity, principal()).job_id == confirmed.job_id
    assert memory.tables["local_plan"][0]["confirmed_at_utc"] == NOW
    assert all(row["job_id"] == confirmed.job_id for row in memory.tables["local_job_unit"])


def test_guard_rechecks_600_second_deadline_after_waiting_for_gate(monkeypatch):
    memory, _, store, _, _, _, _, plan, _ = planned_case(monkeypatch)
    claim = store.claim(NOW)
    # External precheck is at 599s, original transaction lock delays to 600s.
    memory.now = NOW + timedelta(seconds=599)
    memory.tables["local_dashboard_collection_request"][0]["lease_expires_at_utc"] = (
        NOW + timedelta(seconds=630)
    )
    memory.tables["local_dashboard_worker_health"][0].update(
        heartbeat_at_utc=memory.now, expires_at_utc=NOW + timedelta(seconds=614)
    )
    memory.before_gate = lambda: setattr(memory, "now", NOW + timedelta(seconds=600))
    with pytest.raises(LocalRepositoryError):
        store.confirm(claim, plan, principal())
    assert memory.tables["local_job"] == []
    assert memory.tables["local_plan"][0]["confirmed_at_utc"] is None


def test_guard_rejects_wrong_original_control_plan_association(monkeypatch):
    memory, _, store, _, _, _, _, plan, _ = planned_case(monkeypatch)
    claim = store.claim(NOW)
    memory.tables["local_control_request"][0]["result_plan_id"] = "other-plan"
    with pytest.raises(LocalRepositoryError):
        store.confirm(claim, plan, principal())
    assert memory.tables["local_job"] == []


@pytest.mark.parametrize("change", ["plan-expiry", "binding", "revocation", "fence", "lease"])
def test_locked_confirmation_stops_expiry_binding_revocation_and_fencing(monkeypatch, change):
    from cardbi.local_validation.contracts import LocalErrorCode

    memory, _, store, _, _, bound, provider, plan, _ = planned_case(monkeypatch)
    claim = store.claim(NOW)
    if change == "plan-expiry":
        # Earlier plan deadline, while collection consent still valid.
        plan = replace(plan, expires_at_utc=NOW + timedelta(seconds=30))
        memory.tables["local_plan"][0]["expires_at_utc"] = plan.expires_at_utc
        memory.now = plan.expires_at_utc
        memory.tables["local_dashboard_collection_request"][0]["lease_expires_at_utc"] = (
            memory.now + timedelta(seconds=30)
        )
        memory.tables["local_dashboard_worker_health"][0].update(
            heartbeat_at_utc=memory.now, expires_at_utc=memory.now + timedelta(seconds=15)
        )
    elif change == "binding":
        c = importlib.import_module("cardbi.local_validation.dashboard.collection_contracts")
        provider.current = lambda: c.VerifiedBinding(replace(bound, binding_sha256="f" * 64), NOW)
    elif change == "revocation":
        memory.before_gate = lambda: setattr(
            memory, "actor", replace(principal(), role=ApplicationRole.ANALYST)
        )
    elif change == "fence":
        memory.before_gate = lambda: memory.tables["local_dashboard_collection_request"][0].update(
            lease_generation=claim.fence + 1, lease_owner="replacement"
        )
    else:
        memory.before_gate = lambda: setattr(memory, "now", NOW + timedelta(seconds=30))
    with pytest.raises(LocalRepositoryError) as rejected:
        store.confirm(claim, plan, principal())
    if change == "plan-expiry":
        assert rejected.value.code is LocalErrorCode.PLAN_EXPIRED
    assert (
        memory.tables["local_job"] == []
        and memory.tables["local_plan"][0]["confirmed_at_utc"] is None
    )


def test_old_manual_history_refusal_rolls_back_entire_confirmation(monkeypatch):
    from cardbi.local_validation.repository import _source_id

    memory, jobs, _, _, _, _, _, plan, _ = planned_case(monkeypatch)
    source = _source_id(plan.units[0].reuse_key.launch_key)
    memory.tables["local_source_unit"] = [
        dict(source_unit_id=source, generation=1, active_attempt_id=None)
    ]
    memory.tables["local_source_attempt"] = [
        dict(
            source_unit_id=source,
            attempt_id="prior-unknown",
            ordinal=1,
            reserved_at_utc=NOW - timedelta(seconds=1),
            state="unknown",
        )
    ]
    memory.tables["local_plan"][0]["coverage_state_sha256"] = jobs._coverage(memory, plan)
    with pytest.raises(LocalRepositoryError):
        jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "manual-key")
    assert memory.tables["local_job"] == [] and len(memory.tables["local_source_attempt"]) == 1


def test_manual_unknown_commit_recovers_original_job_without_new_budget(monkeypatch):
    memory, jobs, _, _, _, _, _, plan, _ = planned_case(monkeypatch)
    memory.lost = True
    original = jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "original-key")
    replay = jobs.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "original-key")
    assert original.job_id == replay.job_id and len(memory.tables["local_job"]) == 1


def pump_case(monkeypatch):
    from cardbi.local_validation.control_contracts import (
        LocalControlStatus,
        ControlKind,
        ControlState,
    )

    memory, jobs, store, health, authority, bound, provider, plan, identity = planned_case(
        monkeypatch
    )
    # Restart the synthetic request at its initial durable phase.
    memory.tables["local_dashboard_collection_request"][0].update(
        state="queued", control_request_id=None, plan_id=None
    )
    calls = []

    def preview(request, actor, key, correlation):
        calls.append(key)
        return LocalControlStatus(
            "control",
            ControlKind.PREVIEW,
            ControlState.COMPLETED,
            None,
            plan.plan_id,
            None,
            None,
            NOW,
            NOW + timedelta(seconds=600),
            True,
        )

    queries = SimpleNamespace(
        get_control=lambda identity, actor: preview(None, actor, "poll", None),
        get_plan=lambda identity, actor: plan,
    )
    controls = SimpleNamespace(submit_preview=preview)
    pump = modules().CollectionPump(store, controls, queries, jobs, authority, health)
    return memory, jobs, store, pump, calls, identity, plan


def test_pump_one_original_preview_one_job_and_confirmed_queue_wait(monkeypatch):
    memory, _, store, pump, calls, identity, _ = pump_case(monkeypatch)
    for _ in range(3):
        assert pump.tick(memory.now)
    confirmed = store.get(identity, principal())
    assert confirmed.job_id and len(memory.tables["local_job"]) == 1
    assert len(memory.tables["local_source_attempt"]) == 0
    memory.now += timedelta(seconds=700)
    memory.tables["local_dashboard_worker_health"][0].update(
        heartbeat_at_utc=memory.now, expires_at_utc=memory.now + timedelta(seconds=15)
    )
    assert pump.tick(memory.now)
    assert store.get(identity, principal()).job_id == confirmed.job_id
    assert len(memory.tables["local_job"]) == 1
    assert len([key for key in calls if key != "poll"]) == 1


@pytest.mark.parametrize("state", ["failed", "cancelled", "unknown"])
def test_failed_or_unknown_source_stops_without_report_or_repreview(monkeypatch, state):
    memory, _, store, pump, calls, identity, _ = pump_case(monkeypatch)
    for _ in range(3):
        pump.tick(memory.now)
    memory.tables["local_job"][0]["state"] = state
    pump.tick(memory.now)
    assert store.get(identity, principal()).state.value == (
        "unknown" if state == "unknown" else "failed"
    )
    assert not pump.tick(memory.now)
    assert len([key for key in calls if key != "poll"]) == 1


def test_actor_revocation_stops_pump_before_preview_and_records_failure(monkeypatch):
    memory, _, store, pump, calls, identity, _ = pump_case(monkeypatch)
    memory.actor = replace(principal(), role=ApplicationRole.ANALYST)
    pump.tick(memory.now)
    assert (
        calls == [] and memory.tables["local_dashboard_collection_request"][0]["state"] == "failed"
    )


def test_unresolved_confirmation_outcome_stops_unknown_without_new_phase_key(monkeypatch):
    from cardbi.local_validation.contracts import LocalErrorCode

    memory, _, store, pump, calls, identity, _ = pump_case(monkeypatch)
    pump.tick(memory.now)
    pump.tick(memory.now)
    store.confirm = lambda *args: (_ for _ in ()).throw(
        LocalRepositoryError(LocalErrorCode.COMMIT_UNKNOWN)
    )
    pump.tick(memory.now)
    assert store.get(identity, principal()).state.value == "unknown"
    assert not pump.tick(memory.now)
    assert len([key for key in calls if key != "poll"]) == 1


def source_success_case(monkeypatch):
    from cardbi.local_validation.contracts import LocalInputReceipt, LocalJobState

    memory, jobs, store, pump, calls, identity, plan = pump_case(monkeypatch)
    for _ in range(3):
        pump.tick(memory.now)
    record = store.get(identity, principal())
    original = jobs.inspect_job(record.job_id, principal())
    units = tuple(
        replace(
            unit,
            input_receipt=LocalInputReceipt(
                f"receipt-{n}",
                f"{n + 1:064x}",
                f"attempt-{n}",
                unit.reuse_key,
                "a" * 64,
                "b" * 64,
                "c" * 64,
                NOW,
                1,
                1,
                0,
            ),
        )
        for n, unit in enumerate(original.units)
    )
    success = replace(
        original,
        state=LocalJobState.SUCCEEDED,
        units=units,
        snapshot_id="original-report",
        publication_receipt_id="original-published-receipt",
    )
    pump._jobs = SimpleNamespace(inspect_job=lambda job_id, actor: success)
    return memory, store, pump, identity, success


def test_missing_offline_adapter_is_pending_not_fake_publication(monkeypatch):
    memory, store, pump, identity, _ = source_success_case(monkeypatch)
    pump.tick(memory.now)
    record = store.get(identity, principal())
    assert (
        record.state.value == "running" and record.build_id is None and record.snapshot_id is None
    )
    assert record.safe_error.value == "DIMENSIONS_NOT_READY"
    assert len(memory.tables["local_job"]) == 1


def test_offline_build_is_exact_scope_and_replays_unknown_commit_original_key(monkeypatch):
    from cardbi.local_validation.dashboard.publication_contracts import BuildRecord, CommitUnknown

    memory, store, pump, identity, source = source_success_case(monkeypatch)
    calls = []
    committed = []
    build = BuildRecord(
        "offline-build",
        principal().actor_ref,
        spec().scope,
        "a" * 64,
        0,
        None,
        0,
        None,
        NOW + timedelta(days=1),
        "queued",
        None,
    )

    def submit(scope, receipts, actor, source_id, key):
        calls.append((scope, receipts, source_id, key))
        committed.append(build)
        raise CommitUnknown()

    pump._builds = SimpleNamespace(
        find=lambda actor, key: committed[0] if committed else None, submit=submit
    )
    pump.tick(memory.now)
    assert store.get(identity, principal()).build_id == "offline-build"
    assert calls[0][:3] == (
        spec().scope,
        tuple(unit.input_receipt for unit in source.units),
        source.job_id,
    )
    assert len(calls) == 1 and len(memory.tables["local_job"]) == 1


def test_inconclusive_original_build_lookup_stops_unknown_without_submission(monkeypatch):
    from cardbi.local_validation.dashboard.publication_contracts import CommitUnknown

    memory, store, pump, identity, _ = source_success_case(monkeypatch)
    calls = []

    def unknown(*args):
        raise CommitUnknown()

    pump._builds = SimpleNamespace(find=unknown, submit=lambda *args: calls.append(args))
    assert pump.tick(memory.now)
    assert store.get(identity, principal()).state.value == "unknown"
    assert calls == []


@pytest.mark.parametrize("outcome", ["failed", "missing-receipt", "published"])
def test_build_failure_preserves_inputs_and_success_requires_ledger_receipt(monkeypatch, outcome):
    from dataclasses import fields
    from cardbi.local_validation.dashboard.dataset_contracts import content_digest
    from cardbi.local_validation.dashboard.publication_contracts import (
        BuildRecord,
        DashboardDatasetReceipt,
        scope_digest,
    )

    memory, store, pump, identity, source = source_success_case(monkeypatch)
    memory.tables["local_input_version"] = [
        dict(input_version_id=unit.input_receipt.input_version_id, accepted_count=1)
        for unit in source.units
    ]
    fixed_inputs = deepcopy(memory.tables["local_input_version"])
    request = store.get(identity, principal())
    claim = store.claim(memory.now)
    store.advance(claim, modules().CollectionState.RUNNING, build_id="offline-build")
    values = dict(
        snapshot_id="9" * 64,
        build_id="offline-build",
        actor_ref=principal().actor_ref,
        scope_sha256=scope_digest(spec().scope),
        expected_generation=0,
        generation=1,
        lease_generation=1,
        owner_sha256="e" * 64,
        receipt_id="synthetic-published-fixture",
        dataset_sha256="d" * 64,
        manifest_sha256="e" * 64,
        member_sha256="f" * 64,
        dependency_sha256="a" * 64,
        input_count=4,
        member_count=4,
        cell_count=4,
        dependency_count=1,
        published_at_utc=NOW,
    )
    digest = content_digest(
        "cardbi.dashboard-publication.v1",
        tuple(
            (field.name, values[field.name])
            for field in fields(DashboardDatasetReceipt)
            if field.name != "receipt_sha256"
        ),
    )
    receipt = DashboardDatasetReceipt(**values, receipt_sha256=digest)
    # Explicit synthetic ledger fixture, not evidence of actual publication.
    memory.tables["local_dashboard_publication"] = [dict(**values, receipt_sha256=digest)]
    build = BuildRecord(
        "offline-build",
        principal().actor_ref,
        spec().scope,
        "a" * 64,
        0,
        None,
        0,
        None,
        NOW + timedelta(days=1),
        "failed" if outcome == "failed" else "succeeded",
        "9" * 64,
    )
    pump._builds = SimpleNamespace(
        get=lambda identity, actor: build,
        publication=lambda identity, actor: None if outcome == "missing-receipt" else receipt,
    )
    pump.tick(memory.now)
    final = store.get(identity, principal())
    assert final.job_id == request.job_id and len(memory.tables["local_job"]) == 1
    assert memory.tables["local_input_version"] == fixed_inputs
    assert (
        final.state.value
        == {"failed": "failed", "missing-receipt": "unknown", "published": "succeeded"}[outcome]
    )
    assert final.snapshot_id == ("9" * 64 if outcome == "published" else None)


def test_collection_link_failure_rolls_back_old_job_units_plan_and_audit(monkeypatch):
    from cardbi.local_validation.contracts import LocalErrorCode

    memory, _, store, _, _, _, _, plan, _ = planned_case(monkeypatch)
    claim = store.claim(NOW)
    audits = deepcopy(memory.tables["local_event"])

    def fail_link(*args):
        raise LocalRepositoryError(LocalErrorCode.LEASE_LOST)

    monkeypatch.setattr(store, "_save", fail_link)
    with pytest.raises(LocalRepositoryError):
        store.confirm(claim, plan, principal())
    assert memory.tables["local_job"] == []
    assert all(row["job_id"] is None for row in memory.tables["local_job_unit"])
    assert memory.tables["local_plan"][0]["confirmed_at_utc"] is None
    assert memory.tables["local_event"] == audits


def test_expired_lease_after_health_lock_stops_before_job_decision(monkeypatch):
    memory, _, store, readiness, _, _, _, plan, _ = planned_case(monkeypatch)
    claim = store.claim(NOW)
    original = readiness._reader.get_tx

    def delayed(connection, identity):
        memory.now = NOW + timedelta(seconds=31)
        memory.tables["local_dashboard_worker_health"][0].update(
            heartbeat_at_utc=memory.now, expires_at_utc=memory.now + timedelta(seconds=15)
        )
        return original(connection, identity)

    readiness._reader.get_tx = delayed
    memory.writes.clear()
    with pytest.raises(LocalRepositoryError):
        store.confirm(claim, plan, principal())
    assert not any(name == "local_job" for name, values in memory.writes), (
        "Expired lease must stop before shared budget decision"
    )


def test_revocation_while_waiting_for_health_lock_stops_before_job_decision(monkeypatch):
    memory, _, store, readiness, _, _, _, plan, _ = planned_case(monkeypatch)
    claim = store.claim(NOW)
    original = readiness._reader.get_tx

    def delayed(connection, identity):
        memory.actor = replace(principal(), role=ApplicationRole.ANALYST)
        return original(connection, identity)

    readiness._reader.get_tx = delayed
    memory.writes.clear()
    with pytest.raises(LocalRepositoryError):
        store.confirm(claim, plan, principal())
    assert not any(name == "local_job" for name, values in memory.writes)


def test_deadline_crossed_during_original_coverage_reads_stops_before_job_decision(monkeypatch):
    memory, jobs, store, _, _, _, _, plan, _ = planned_case(monkeypatch)
    claim = store.claim(NOW)
    memory.now = NOW + timedelta(seconds=599)
    memory.tables["local_dashboard_collection_request"][0]["lease_expires_at_utc"] = (
        NOW + timedelta(seconds=630)
    )
    memory.tables["local_dashboard_worker_health"][0].update(
        heartbeat_at_utc=memory.now, expires_at_utc=memory.now + timedelta(seconds=15)
    )
    original = jobs._coverage

    def delayed(connection, frozen):
        value = original(connection, frozen)
        memory.now = NOW + timedelta(seconds=600)
        return value

    jobs._coverage = delayed
    memory.writes.clear()
    with pytest.raises(LocalRepositoryError):
        store.confirm(claim, plan, principal())
    assert not any(name == "local_job" for name, values in memory.writes)


def modules():
    assert importlib.util.find_spec("cardbi.local_validation.dashboard.collection"), (
        "durable collection service/pump missing"
    )
    return importlib.import_module("cardbi.local_validation.dashboard.collection")


def spec():
    return CollectionSpec(DashboardScope(WINDOW, None, principal().institution_ids), True)


def test_submit_rejects_nonadmin_before_repository():
    module = modules()
    calls = []
    service = module.CollectionService(SimpleNamespace(submit=lambda *args: calls.append(args)))
    with pytest.raises(LocalRepositoryError):
        service.submit(spec(), replace(principal(), role=ApplicationRole.ANALYST), "key", "corr")
    assert calls == []


def test_collection_payload_and_phase_keys_do_not_drop_scope_or_identity():
    modules()
    c = importlib.import_module("cardbi.local_validation.dashboard.collection_contracts")
    assert c.phase_key("request1", "confirm") == c.phase_key("request1", "confirm")
    assert c.phase_key("request1", "confirm") != c.phase_key("request1", "preview")
    assert c.payload_digest(spec()) != c.payload_digest(
        replace(
            spec(), scope=replace(spec().scope, institution_ids=spec().scope.institution_ids[:1])
        )
    )


def test_shared_confirmation_guard_runs_before_any_budget_write():
    from cardbi.local_validation.repository import MySqlLocalJobRepository
    from cardbi.local_validation.contracts import LocalErrorCode

    helper = getattr(MySqlLocalJobRepository, "_confirm_plan_tx", None)
    assert callable(helper), "manual and collection confirmation must share a transaction helper"
    writes = []
    marker = object()
    jobs = MySqlLocalJobRepository(SimpleNamespace(dialect=SimpleNamespace(name="mysql")))
    jobs._confirmed_plan_tx = lambda *args: None
    jobs._load_plan = lambda *args: SimpleNamespace(plan_sha256="digest")
    jobs._authorize = lambda *args: None

    def guard(connection, plan, existing):
        assert connection is marker and existing is None
        raise LocalRepositoryError(LocalErrorCode.PLAN_EXPIRED)

    with pytest.raises(LocalRepositoryError):
        helper(jobs, marker, "plan", "digest", principal(), "keyhash", guard=guard)
    assert writes == []
