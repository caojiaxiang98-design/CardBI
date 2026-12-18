"""Download audit writer: real gated adapter, synthetic statement-result seam."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

from cardbi.contracts.access import ApplicationRole
from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.contracts import LocalErrorCode, LocalReportSpec
from cardbi.local_validation.console_service import LocalConsoleService
from cardbi.local_validation.control_repository import MySqlLocalControlRepository
from cardbi.local_validation.report_builder import local_report_request_sha256
from cardbi.local_validation.repository import LocalRepositoryError, QUEUE_GATE_ID
from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
from cardbi.reporting.reconciliation import local_report_identity
from tests.helpers.local_validation import NOW, principal, filters
from tests.unit.local_validation.test_queue_hooks import Rows
from tests.unit.local_validation.test_snapshot_reads import published  # noqa: F401
from tests.unit.local_validation.test_report_builder import COMMITTED

SNAPSHOT = "b" * 64
CORRELATION = "0123456789abcdef0123456789abcdef"


class AuditMemory:
    """Not SQL/grant evidence; keeps actual writer authorization and TX code."""

    dialect = SimpleNamespace(name="mysql")

    def __init__(self):
        spec = LocalReportSpec(filters().window, None, principal().institution_ids, filters())
        digest = local_report_request_sha256(spec)
        self.header = dict(
            snapshot_id=SNAPSHOT,
            mode="local_nonformal",
            job_id="creator",
            state="frozen",
            frozen_at_utc=NOW,
            published_at_utc=NOW,
            publication_receipt_id="c" * 64,
            request_sha256=digest,
            report_id=local_report_identity(digest),
            owner_actor_ref=principal().actor_ref,
            plan_actor_ref=principal().actor_ref,
            plan_id="plan",
            plan_request_sha256=digest,
            window_start=spec.window.start,
            window_end=spec.window.end,
            comparison_start=None,
            comparison_end=None,
        )
        self.events, self.writes, self.trace = {}, [], []
        self.fault = None
        self.readback = False
        self.before_readback = lambda: None
        self.institutions = principal().institution_ids

    @contextmanager
    def begin(self):
        before = dict(self.events), list(self.writes)
        self.trace.append("begin")
        try:
            yield self
            if self.fault == "rollback":
                raise OperationalError("synthetic", {}, Exception(2013, "lost"))
        except BaseException:
            self.events, self.writes = before
            self.trace.append("rollback")
            raise
        self.trace.append("commit")
        if self.fault == "ack":
            raise OperationalError("synthetic", {}, Exception(2013, "lost"))

    @contextmanager
    def connect(self):
        self.before_readback()
        self.readback = True
        self.trace.append("readback")
        try:
            yield self
        finally:
            self.readback = False

    def execute(self, statement):
        params, sql = statement.compile().params, str(statement)
        if not statement.is_select:
            assert not self.readback, "unknown ACK recovery must never write"
            assert statement.is_insert and statement.table.name == "local_event"
            if self.fault == "permission":
                raise OperationalError("synthetic", {}, Exception(1142, "denied"))
            self.events[params["event_id"]] = params
            self.writes.append(params)
            return Rows()
        if "local_report_snapshot" in sql:
            return Rows(self.header)
        if "local_job_filter" in sql:
            return Rows(
                rows=[
                    dict(dimension="institution", institution_id="", value=value)
                    for value in self.institutions
                ]
            )
        assert "local_event" in sql, "audit must not read source/input/credential tables"
        if params.get("event_id_1") == QUEUE_GATE_ID:
            assert "FOR UPDATE" in sql
            self.trace.append("gate")
            return Rows((QUEUE_GATE_ID,))
        return Rows(
            rows=[
                row
                for row in self.events.values()
                if row["event_id"] == params.get("event_id_1")
                or (
                    row["action"] == params.get("action_1")
                    and row["correlation_id"] == params.get("correlation_id_1")
                )
            ]
        )


@pytest.fixture
def audit_case():
    memory = AuditMemory()

    class Authority:
        current = principal()

        def current_principal(self, actor_ref):
            assert actor_ref == principal().actor_ref
            if self.current is None:
                raise KeyError("synthetic missing actor")
            return self.current

    authority = Authority()
    clock = [NOW + timedelta(seconds=1)]
    repo = MySqlLocalControlRepository(memory, actor_authority=authority, clock=lambda: clock[0])
    return repo, memory, authority, clock


def test_audit_records_exact_release_identity_once_and_observes_immutable_replay(audit_case):
    repo, memory, _, clock = audit_case
    assert repo.record_html_download(SNAPSHOT, principal(), CORRELATION) is None
    assert len(memory.writes) == 1
    row = memory.writes[0]
    assert row | {"event_id": "ignored"} == dict(
        event_id="ignored",
        actor_ref="synthetic-admin",
        action="html_download_authorized",
        object_ref=SNAPSHOT,
        safe_code=None,
        correlation_id=CORRELATION,
        occurred_at_utc=NOW + timedelta(seconds=1),
    )
    assert memory.trace == ["begin", "gate", "commit"]
    clock[0] += timedelta(seconds=10)
    assert repo.record_html_download(SNAPSHOT, principal(), CORRELATION) is None
    assert memory.writes == [row] and row["occurred_at_utc"] == NOW + timedelta(seconds=1)


def test_commit_ack_is_success_only_after_exact_durable_event_readback(audit_case):
    repo, memory, _, _ = audit_case
    memory.fault = "ack"
    assert repo.record_html_download(SNAPSHOT, principal(), CORRELATION) is None
    assert len(memory.writes) == 1 and memory.trace[-1] == "readback"


def test_replay_unknown_ack_observes_original_event_without_renewing_time(audit_case):
    repo, memory, _, clock = audit_case
    repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    original = dict(next(iter(memory.events.values())))
    clock[0] += timedelta(seconds=10)
    memory.fault = "ack"
    assert repo.record_html_download(SNAPSHOT, principal(), CORRELATION) is None
    assert list(memory.events.values()) == [original]
    assert len(memory.writes) == 1 and memory.trace[-1] == "readback"


def test_unknown_ack_rejects_even_valid_but_different_durable_event_time(audit_case):
    """A range check alone can mistake another event time for this commit."""
    repo, memory, _, _ = audit_case
    memory.fault = "ack"

    def change_durable_time():
        next(iter(memory.events.values()))["occurred_at_utc"] = NOW

    memory.before_readback = change_durable_time
    with pytest.raises(LocalRepositoryError):
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert len(memory.writes) == 1
    assert memory.trace == ["begin", "gate", "commit", "readback"]


@pytest.mark.parametrize("drift", ["missing", "actor", "snapshot", "duplicate", "authority"])
def test_unknown_ack_requires_exact_event_and_fresh_authorization(audit_case, drift):
    repo, memory, authority, _ = audit_case
    memory.fault = "ack"

    def corrupt_readback():
        row = next(iter(memory.events.values()))
        if drift == "missing":
            memory.events.clear()
        elif drift == "duplicate":
            memory.events["e" * 64] = row | {"event_id": "e" * 64}
        elif drift == "authority":
            authority.current = None
        else:
            row["actor_ref" if drift == "actor" else "object_ref"] = "foreign"

    memory.before_readback = corrupt_readback
    with pytest.raises(LocalRepositoryError):
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert len(memory.writes) == 1


def test_unavailable_readback_cannot_confirm_commit(audit_case):
    repo, memory, _, _ = audit_case
    memory.fault = "ack"

    def disconnected():
        raise OperationalError("synthetic", {}, Exception(2013, "lost"))

    memory.before_readback = disconnected
    with pytest.raises(LocalRepositoryError) as error:
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert error.value.code is LocalErrorCode.COMMIT_UNKNOWN
    assert len(memory.writes) == 1


def test_same_request_cannot_bind_another_authorized_snapshot_but_new_request_can(audit_case):
    repo, memory, _, _ = audit_case
    repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    memory.header["snapshot_id"] = "d" * 64
    with pytest.raises(LocalRepositoryError):
        repo.record_html_download("d" * 64, principal(), CORRELATION)
    assert len(memory.writes) == 1
    assert repo.record_html_download("d" * 64, principal(), "f" * 32) is None
    assert len(memory.writes) == 2
    assert len(memory.events) == 2


@pytest.mark.parametrize(
    "fault,code",
    [("rollback", LocalErrorCode.COMMIT_UNKNOWN), ("permission", LocalErrorCode.UNAUTHORIZED)],
)
def test_unconfirmed_or_refused_audit_never_returns_success(audit_case, fault, code):
    repo, memory, _, _ = audit_case
    memory.fault = fault
    with pytest.raises(LocalRepositoryError) as error:
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert error.value.code is code
    assert not memory.events and not memory.writes


@pytest.mark.parametrize(
    "field,value",
    [
        ("object_ref", "d" * 64),
        ("actor_ref", "foreign"),
        ("action", "not_download"),
        ("safe_code", "SOURCE_FAILED"),
        ("correlation_id", "f" * 32),
        ("event_id", "e" * 64),
        ("occurred_at_utc", NOW + timedelta(days=1)),
    ],
)
def test_replay_refuses_conflicting_or_corrupt_durable_event(audit_case, field, value):
    repo, memory, _, _ = audit_case
    repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    row = next(iter(memory.events.values()))
    row[field] = value
    written = list(memory.writes)
    with pytest.raises(LocalRepositoryError):
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert memory.writes == written


@pytest.mark.parametrize(
    "correlation", ["", "a" * 31, "a" * 33, "A" * 32, "https://example.invalid", "a" * 31 + "\n"]
)
def test_server_correlation_must_be_exact_lowercase_uuid_hex(audit_case, correlation):
    repo, memory, _, _ = audit_case
    with pytest.raises((LocalRepositoryError, SnapshotContractError)):
        repo.record_html_download(SNAPSHOT, principal(), correlation)
    assert not memory.writes and memory.trace == []


@pytest.mark.parametrize("snapshot", ["", "a" * 63, "A" * 64, "../report"])
def test_snapshot_requires_existing_digest_shape(audit_case, snapshot):
    repo, memory, _, _ = audit_case
    with pytest.raises((LocalRepositoryError, SnapshotContractError)):
        repo.record_html_download(snapshot, principal(), CORRELATION)
    assert not memory.writes and memory.trace == []


@pytest.mark.parametrize("drift", ["missing", "role", "scope", "actor", "absent_authority"])
def test_current_actor_is_independently_authorized_not_just_caller_principal(audit_case, drift):
    repo, memory, authority, _ = audit_case
    if drift == "missing":
        authority.current = None
    elif drift == "role":
        authority.current = replace(principal(), role=ApplicationRole.ANALYST)
    elif drift == "scope":
        authority.current = replace(principal(), institution_ids=(principal().institution_ids[0],))
    elif drift == "actor":
        authority.current = replace(principal(), actor_ref="other")
    else:
        repo._authority = None
    with pytest.raises(LocalRepositoryError):
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert not memory.writes


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner_actor_ref", "foreign"),
        ("plan_actor_ref", "foreign"),
        ("state", "staged"),
        ("mode", "formal"),
        ("frozen_at_utc", None),
        ("published_at_utc", None),
        ("publication_receipt_id", None),
        ("request_sha256", "f" * 64),
        ("plan_request_sha256", "f" * 64),
        ("report_id", "f" * 64),
    ],
)
def test_snapshot_metadata_must_bind_creator_scope_and_published_frozen_identity(
    audit_case, field, value
):
    repo, memory, _, _ = audit_case
    memory.header[field] = value
    with pytest.raises(LocalRepositoryError):
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert not memory.writes


def test_snapshot_institutions_require_authority_even_for_matching_caller(audit_case):
    repo, memory, authority, _ = audit_case
    owner = replace(principal(), institution_ids=principal().institution_ids[:1])
    authority.current = owner
    with pytest.raises(LocalRepositoryError) as error:
        repo.record_html_download(SNAPSHOT, owner, CORRELATION)
    assert error.value.code is LocalErrorCode.UNAUTHORIZED
    assert not memory.writes


@pytest.mark.parametrize(
    "field,value",
    [
        ("frozen_at_utc", NOW + timedelta(seconds=1)),
        ("published_at_utc", NOW + timedelta(days=1)),
        ("publication_receipt_id", ""),
    ],
)
def test_invalid_publication_chronology_or_receipt_cannot_authorize(audit_case, field, value):
    repo, memory, _, _ = audit_case
    memory.header[field] = value
    with pytest.raises((LocalRepositoryError, SnapshotContractError)):
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert not memory.writes


def test_missing_snapshot_fails_without_event(audit_case):
    repo, memory, _, _ = audit_case
    memory.header = None
    with pytest.raises(LocalRepositoryError) as error:
        repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert error.value.status_code == 404
    assert not memory.events


@pytest.mark.parametrize(
    "bad", [None, "actor", "scope", "expired-input", "expired-html", "unpublished", "audit"]
)
def test_facade_real_frozen_reader_and_writer_release_barrier(
    audit_case,
    published,  # noqa: F811 -- imported fixture
    bad,
):
    """Keep real READ validation and gated CONTROL, mocking SQL transport only."""
    repo, memory, _, clock = audit_case
    snapshot = published.envelope.snapshot_id
    spec = published.envelope.request
    digest = local_report_request_sha256(spec)
    memory.header.update(
        snapshot_id=snapshot,
        request_sha256=digest,
        plan_request_sha256=digest,
        report_id=local_report_identity(digest),
        window_start=spec.window.start,
        window_end=spec.window.end,
        frozen_at_utc=published.now,
        published_at_utc=published.now,
    )
    clock[0] = published.now
    actor = principal()
    if bad == "actor":
        actor = replace(actor, actor_ref="foreign")
    elif bad == "scope":
        actor = replace(actor, institution_ids=actor.institution_ids[:1])
    elif bad == "expired-input":
        published.now = COMMITTED + timedelta(days=30)
    elif bad == "expired-html":
        published.now = published.rows["local_artifact"][0]["expires_at_utc"]
    elif bad == "unpublished":
        published.rows["local_report_snapshot"][0].update(
            publication_receipt_id=None, published_at_utc=None
        )
        published.rows["local_artifact"].pop()
    elif bad == "audit":
        memory.fault = "permission"
    reports = MySqlLocalSnapshotRepository(
        published.engine, None, published.store, clock=lambda: published.now
    )
    facade = LocalConsoleService(repo, repo, repo, reports)
    if bad is None:
        assert (
            facade.download_html(snapshot, actor, CORRELATION)
            == published.store.objects["b" * 64][1]
        )
        assert len(memory.writes) == 1
        assert memory.writes[0]["object_ref"] == snapshot
    else:
        with pytest.raises((LocalRepositoryError, SnapshotContractError)):
            facade.download_html(snapshot, actor, CORRELATION)
        assert not memory.events and not memory.writes
    assert published.store.active == 0


def test_event_id_is_deterministic_across_fresh_repository_instances(audit_case):
    repo, memory, authority, clock = audit_case
    other_memory = AuditMemory()
    other = MySqlLocalControlRepository(
        other_memory, actor_authority=authority, clock=lambda: clock[0]
    )
    repo.record_html_download(SNAPSHOT, principal(), CORRELATION)
    other.record_html_download(SNAPSHOT, principal(), CORRELATION)
    assert memory.writes == other_memory.writes
