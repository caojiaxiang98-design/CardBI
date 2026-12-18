"""Archive held proof/expiry tests, fixed-kind legacy isolation and real fresh files."""

from dataclasses import replace
from datetime import timedelta
import json

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from tests.helpers.local_validation import principal
from tests.unit.local_validation.dashboard.test_archive import setup, ready


def test_ready_gate_rechecks_clock_after_parent_or_dml_work():
    env = setup()
    status = env.api.submit(env.query, principal(), "gate-clock")
    env.rows.before_finish = lambda: setattr(
        env.clock, "now", env.clock.now + timedelta(seconds=31)
    )
    env.pump.tick(env.clock.now)
    assert env.rows.records[status.archive_id].state != "ready", (
        "expired claim must not finish after long gate work"
    )


def test_ready_unknown_commit_recovers_same_identity_without_render_retry():
    env = setup()
    status = env.api.submit(env.query, principal(), "ready-unknown")
    original = env.rows.save

    def ambiguous(row, claim):
        original(row, claim)
        if row.state == "ready":
            env.rows.unknown = "commit"

    env.rows.save = ambiguous
    env.pump.tick(env.clock.now)
    assert env.rows.records[status.archive_id].state == "ready"
    assert not env.pump.tick(env.clock.now)
    assert len(env.files.objects) == 2
    assert env.api.download(status.archive_id, principal(), "recovered")


def test_old_claim_cannot_publish_real_live_candidate():
    from cardbi.local_validation.dashboard.archive_artifacts import prepare_archive

    env = setup()
    env.api.submit(env.query, principal(), "stale-held")
    claim = env.repo.claim(env.clock.now)
    with env.parents.hold(env.query, principal()) as parent:
        with prepare_archive(claim.record, parent, env.files, env.renderer) as candidate:
            env.clock.now += timedelta(seconds=31)
            newer = env.repo.claim(env.clock.now)
            assert newer.fence > claim.fence
            with pytest.raises(SnapshotContractError):
                env.repo.finish(claim, candidate)
            assert env.rows.records[claim.record.archive_id].state != "ready"
    with pytest.raises(SnapshotContractError):
        env.repo.finish(newer, candidate)  # released candidate cannot be recycled


def test_queued_unsupported_renderer_fails_closed():
    env = setup()
    status = env.api.submit(env.query, principal(), "queued-version")
    spec = env.renderer.spec()
    env.renderer.spec = lambda: replace(spec, renderer_version="unsupported.v9")
    env.pump.tick(env.clock.now)
    assert env.rows.records[status.archive_id].state == "failed" and env.files.objects == {}


@pytest.mark.parametrize(
    "change", ["duplicate", "unknown", "version", "html-kind", "query", "parent"]
)
def test_closed_proof_rejects_corrupt_receipt_or_binding(change):
    from cardbi.local_validation.dashboard.archive_artifacts import proof_from_json

    env, identity = ready()
    row = env.rows.records[identity]
    meta, encoded = env.files.objects[row.receipt.artifact_id]
    if change == "duplicate":
        corrupt = encoded.replace(b'"proof":', b'"proof":{},"proof":')
    else:
        value = json.loads(encoded)
        if change == "unknown":
            value["proof"]["unapproved"] = "x"
        elif change == "version":
            value["version"] = "v9"
        elif change == "html-kind":
            value["proof"]["html"]["kind"] = "report-html"
        elif change == "query":
            value["proof"]["query_sha256"] = "f" * 64
        else:
            value["proof"]["publication_sha256"] = "f" * 64
        from cardbi.contracts.report_input import _canonical

        corrupt = _canonical(value)
    with pytest.raises(SnapshotContractError):
        proof = proof_from_json(corrupt)
        with env.parents.hold(row.query, principal()) as parent:
            proof.check(row, parent.binding)


def test_revoked_parent_blocks_enqueue_before_any_archive_write():
    env = setup()
    env.pubrows.history.clear()
    with pytest.raises(SnapshotContractError):
        env.api.submit(env.query, principal(), "not-published")
    assert env.rows.records == {} and env.files.loads == 0


def test_outside_snapshot_subset_rejected_before_enqueue():
    from datetime import date
    from cardbi.contracts.report_input import DateWindow

    env = setup()
    query = replace(
        env.query,
        selection=replace(
            env.query.selection,
            scope=replace(
                env.query.selection.scope, window=DateWindow(date(2026, 9, 1), date(2026, 9, 2))
            ),
        ),
    )
    with pytest.raises(SnapshotContractError):
        env.api.submit(query, principal(), "outside")
    assert env.rows.records == {}


@pytest.mark.parametrize("kind", ["dashboard-html", "dashboard-archive-receipt"])
def test_legacy_snapshot_cannot_substitute_new_kind(kind):
    from tests.unit.local_validation.test_snapshot_reads import published as fixture
    from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository

    case = fixture.__wrapped__()
    case.rows["local_artifact"][0]["kind"] = kind
    repository = MySqlLocalSnapshotRepository(case.engine, None, case.store, clock=lambda: case.now)
    with pytest.raises(SnapshotContractError):
        repository.resolve(case.envelope.snapshot_id, principal())


def test_fixed_artifact_allowlist_is_not_arbitrary():
    env, identity = ready()
    row = env.rows.records[identity]
    for kind in (
        "report-html",
        "publication-receipt",
        "dashboard-html",
        "dashboard-archive-receipt",
    ):
        replace(row.html, kind=kind).__post_init__()
    with pytest.raises(SnapshotContractError):
        replace(row.html, kind="arbitrary-upload")


def test_actual_protected_store_fresh_synthetic_root(tmp_path):
    from cardbi.local_validation.dashboard.archive import DashboardArchiveService, ArchivePump
    from cardbi.local_validation.report_artifact_store import ProtectedLocalReportArtifactStore
    from tests.unit.local_validation.test_report_artifact_store import facts
    from tests.unit.local_validation.test_storage import synthetic_settings, abundant_space

    env = setup()
    settings = synthetic_settings(tmp_path)
    files = ProtectedLocalReportArtifactStore(
        settings, acl_reader=facts, free_bytes=abundant_space, clock=lambda: env.clock.now
    )
    api = DashboardArchiveService(
        env.control,
        env.control,
        env.parents,
        files,
        actors=env.actors,
        clock=lambda: env.clock.now,
        renderer=env.renderer,
    )
    pump = ArchivePump(
        env.repo,
        env.parents,
        files,
        actors=env.actors,
        clock=lambda: env.clock.now,
        renderer=env.renderer,
    )
    status = api.submit(env.query, principal(), "real-protected")
    assert pump.tick(env.clock.now)
    assert api.get(status.archive_id, principal()).state == "ready"
    data = api.download(status.archive_id, principal(), "actual-audit")
    assert data.startswith(b"<!DOCTYPE html>") or b"<!doctype html>" in data.lower()
    assert len(env.rows.events) == 1
    assert len(list(settings.report_root.iterdir())) == 2


def test_archive_identity_change_after_audit_releases_no_bytes():
    env, identity = ready()
    original = env.rows.append_event

    def changed(event):
        original(event)
        env.rows.records[identity] = replace(env.rows.records[identity], state="expired")

    env.rows.append_event = changed
    with pytest.raises(SnapshotContractError):
        env.api.download(identity, principal(), "concurrent-expire")


@pytest.mark.parametrize("ready_state", [False, True])
def test_ordinary_query_mapping_roundtrip_and_exact_receipt_size(ready_state):
    from cardbi.local_validation.dashboard.archive_mapping import encode_request, decode_record
    from cardbi.local_validation.dashboard.archive_artifacts import receipt_metadata

    env = setup()
    status = env.api.submit(env.query, principal(), "mapping")
    if ready_state:
        env.pump.tick(env.clock.now)
    row = env.rows.records[status.archive_id]
    encoded = encode_request(row)
    decoded = decode_record(encoded.header, encoded.institutions, encoded.filters)
    assert decoded == row
    if ready_state:
        with env.parents.hold(row.query, principal()) as parent:
            metadata = receipt_metadata(decoded, parent.binding)
            assert metadata == env.files.objects[row.receipt.artifact_id][0]


@pytest.mark.parametrize(
    "field,value",
    [
        ("payload_sha256", "f" * 64),
        ("query_sha256", "f" * 64),
        ("scope_sha256", "f" * 64),
        ("institution_count", 1),
        ("filter_count", 1),
    ],
)
def test_corrupt_ordinary_request_binding_fails_closed(field, value):
    from cardbi.local_validation.dashboard.archive_mapping import encode_request, decode_record

    env = setup()
    status = env.api.submit(env.query, principal(), "corrupt-mapping")
    encoded = encode_request(env.rows.records[status.archive_id])
    with pytest.raises(SnapshotContractError):
        decode_record(encoded.header | {field: value}, encoded.institutions, encoded.filters)


def test_filter_scalar_and_composite_mid_mapping_is_exact():
    from cardbi.local_validation.contracts import LocalMerchantKey
    from cardbi.local_validation.dashboard.archive_mapping import encode_request, decode_record

    env = setup()
    query = replace(
        env.query,
        selection=replace(
            env.query.selection,
            payment_channel_ids=("001", "支付 / 特殊"),
            merchant_keys=(
                LocalMerchantKey(env.query.selection.scope.institution_ids[0], "000 MID"),
            ),
        ),
    )
    status = env.api.submit(query, principal(), "filter-mapping")
    encoded = encode_request(env.rows.records[status.archive_id])
    assert len(encoded.filters) == 3
    assert decode_record(encoded.header, encoded.institutions, encoded.filters).query == query
    bad = tuple(dict(row) for row in encoded.filters)
    bad[0]["ordinal"] = 99
    with pytest.raises(SnapshotContractError):
        decode_record(encoded.header, encoded.institutions, bad)


def test_web_composition_cannot_hold_worker_sql_capability():
    from cardbi.local_validation.dashboard.archive import DashboardArchiveService

    env = setup()
    with pytest.raises(SnapshotContractError):
        DashboardArchiveService(
            env.repo,
            env.repo,
            env.parents,
            env.files,
            actors=env.actors,
            clock=lambda: env.clock.now,
            renderer=env.renderer,
        )
    with pytest.raises(SnapshotContractError):
        env.control.claim(env.clock.now)


def test_render_and_artifact_reads_are_outside_ready_audit_transactions():
    from contextlib import contextmanager

    env = setup()
    active = [False]
    original = env.rows.transaction

    @contextmanager
    def transaction(*, write=False):
        with original(write=write) as tx:
            active[0] = write
            try:
                yield tx
            finally:
                active[0] = False

    env.rows.transaction = transaction
    render = env.renderer.render

    def rendering(view, expected):
        assert not active[0]
        return render(view, expected)

    env.renderer.render = rendering
    status = env.api.submit(env.query, principal(), "no-heavy-gate")
    env.files.on_read = lambda: (
        pytest.fail("file population read inside gate") if active[0] else None
    )
    env.pump.tick(env.clock.now)
    assert env.rows.records[status.archive_id].state == "ready"
    env.files.on_read = lambda: (
        pytest.fail("file population read inside gate") if active[0] else None
    )
    assert env.api.download(status.archive_id, principal(), "short-audit")


@pytest.mark.parametrize(
    "key", [False, 1, "", "x" * 129, "\ud800"], ids=["bool", "int", "empty", "size", "surrogate"]
)
def test_malformed_idempotency_key_has_closed_error(key):
    env = setup()
    with pytest.raises(SnapshotContractError):
        env.api.submit(env.query, principal(), key)
    assert env.rows.records == {}


def test_unknown_stored_filter_dimension_has_closed_error():
    from cardbi.local_validation.dashboard.archive_mapping import encode_request, decode_record

    env = setup()
    query = replace(env.query, selection=replace(env.query.selection, card_types=("Visa",)))
    status = env.api.submit(query, principal(), "unknown-field")
    encoded = encode_request(env.rows.records[status.archive_id])
    with pytest.raises(SnapshotContractError):
        decode_record(
            encoded.header,
            encoded.institutions,
            (encoded.filters[0] | {"dimension": "unapproved"},),
        )


def test_unknown_stored_safe_error_erases_database_text():
    from cardbi.local_validation.dashboard.archive_mapping import encode_request, decode_record

    env = setup()
    status = env.api.submit(env.query, principal(), "closed-database-error")
    encoded = encode_request(env.rows.records[status.archive_id])
    with pytest.raises(SnapshotContractError) as caught:
        decode_record(
            encoded.header | {"safe_error": "private/path"}, encoded.institutions, encoded.filters
        )
    assert "private/path" not in str(caught.value)


def test_held_query_capability_cannot_enqueue_a_different_query():
    from cardbi.local_validation.dashboard.archive_contracts import archive_identity

    env = setup()
    status = env.api.submit(env.query, principal(), "original-held-query")
    original = env.rows.records[status.archive_id]
    identity, key_hash = archive_identity(principal().actor_ref, "different-held-query")
    changed = replace(env.query, selection=replace(env.query.selection, currencies=("USD",)))
    forged = replace(original, archive_id=identity, key_sha256=key_hash, query=changed)
    with env.parents.hold(env.query, principal()) as held:
        with pytest.raises(SnapshotContractError):
            env.control.create(forged, held)
    assert identity not in env.rows.records


@pytest.mark.parametrize(
    "role,username,allowed",
    [
        ("read", "cardbi_dashboard_read_test", True),
        ("control", "cardbi_dashboard_control_test", True),
        ("worker", "cardbi_dashboard_worker_test", True),
        ("read", "root", False),
        ("control", "root", False),
        ("worker", "root", False),
        ("read", "cardbi_7c_read_abcd", False),
        ("control", "cardbi_7c_control_abcd", False),
        ("worker", "cardbi_7c_worker_abcd", False),
        ("read", "cardbi_dashboard_control_test", False),
        ("control", "cardbi_dashboard_worker_test", False),
        ("worker", "cardbi_dashboard_read_test", False),
    ],
)
def test_native_capability_accepts_only_exact_approved_accounts_without_sql(
    role, username, allowed
):
    from types import SimpleNamespace
    from importlib import import_module

    native = import_module("tests.integration.local_validation.dashboard.test_archive_audit")
    check = getattr(native, "_approved_archive_account", None)
    assert callable(check), "native identity guard needs an offline exact-account boundary"

    def forbidden():
        pytest.fail("offline account check must never connect or issue SQL")

    engine = SimpleNamespace(
        dialect=SimpleNamespace(name="mysql"),
        url=SimpleNamespace(host="127.0.0.1", port=3307, database="cardbi_test", username=username),
        connect=forbidden,
    )
    if allowed:
        assert check(engine, role) == username
    else:
        with pytest.raises(RuntimeError):
            check(engine, role)


@pytest.mark.parametrize(
    "role,write,lock,expected",
    [
        ("control", True, True, "shared"),
        ("worker", True, True, "exclusive"),
        ("control", True, False, "plain"),
        ("read", False, False, "plain"),
        ("read", False, True, "denied"),
        ("read", True, True, "denied"),
        ("control", False, True, "denied"),
        ("worker", False, True, "denied"),
    ],
)
def test_actual_archive_load_sql_uses_minimal_role_lock(role, write, lock, expected):
    from types import SimpleNamespace
    from sqlalchemy.dialects import mysql
    from cardbi.local_validation.dashboard.archive_sql import SqlArchiveTransaction

    statements = []

    class Connection:
        def execute(self, statement):
            statements.append(statement)
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: None))

    transaction = SqlArchiveTransaction(Connection(), role, write)
    if expected == "denied":
        with pytest.raises(SnapshotContractError):
            transaction.load("a" * 64, principal().actor_ref, lock=lock)
        assert statements == []
        return
    assert transaction.load("a" * 64, principal().actor_ref, lock=lock) is None
    assert len(statements) == 1
    sql = str(statements[0].compile(dialect=mysql.dialect())).upper()
    assert "ACTOR_REF =" in sql and "ARCHIVE_ID =" in sql
    if expected == "shared":
        assert "FOR UPDATE" not in sql
        assert "LOCK IN SHARE MODE" in sql or "FOR SHARE" in sql
    elif expected == "exclusive":
        assert "FOR UPDATE" in sql and "SHARE" not in sql
    else:
        assert "FOR UPDATE" not in sql and "SHARE" not in sql


def test_worker_claim_actual_sql_remains_exclusive_skip_locked():
    from types import SimpleNamespace
    from datetime import UTC, datetime
    from sqlalchemy.dialects import mysql
    from cardbi.local_validation.dashboard.archive_sql import SqlArchiveTransaction

    statements = []

    class Connection:
        def execute(self, statement):
            statements.append(statement)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    assert (
        SqlArchiveTransaction(Connection(), "worker", True).next_claimable(
            datetime(2026, 10, 27, tzinfo=UTC)
        )
        is None
    )
    sql = str(statements[0].compile(dialect=mysql.dialect())).upper()
    assert "FOR UPDATE SKIP LOCKED" in sql


@pytest.mark.parametrize("role", ["control", "read"])
@pytest.mark.parametrize("action", ["claim", "save"])
def test_nonworker_paths_never_emit_exclusive_claim_or_update(role, action):
    from types import SimpleNamespace
    from datetime import UTC, datetime
    from cardbi.local_validation.dashboard.archive_sql import SqlArchiveTransaction

    def forbidden(*args, **kwargs):
        pytest.fail("non-Worker exclusive/DML path reached a connection")

    transaction = SqlArchiveTransaction(SimpleNamespace(execute=forbidden), role, True)
    with pytest.raises(SnapshotContractError):
        if action == "claim":
            transaction.next_claimable(datetime(2026, 10, 27, tzinfo=UTC))
        else:
            transaction.save(None, None)


def test_parent_gate_queries_are_shared_aggregate_only_reads():
    from types import SimpleNamespace
    from sqlalchemy.dialects import mysql
    from cardbi.local_validation.dashboard.archive_sql import SqlArchiveParentLookup
    from cardbi.local_validation.dashboard.dataset_mapping import encode, receipt_values

    env = setup()
    state = env.pubrows.datasets[env.query.snapshot_id]
    encoded = encode(state)
    proof = receipt_values(env.pubrows.history[env.query.snapshot_id])
    statements = []

    class Connection:
        def execute(self, statement):
            statements.append(statement)
            table = statement.get_final_froms()[0].name
            values = {
                "local_dashboard_dataset": encoded["dataset"],
                "local_dashboard_input": encoded["input"],
                "local_dashboard_publication": (proof,),
            }[table]
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(
                    first=lambda: values[0] if values else None, all=lambda: values
                )
            )

    lookup = SqlArchiveParentLookup(SimpleNamespace(dialect=SimpleNamespace(name="mysql")))
    header, publication = lookup.lookup(env.query.snapshot_id, Connection())
    assert header == state.header and publication == env.pubrows.history[env.query.snapshot_id]
    assert len(statements) == 3
    for statement in statements:
        sql = str(statement.compile(dialect=mysql.dialect())).upper()
        assert "FOR UPDATE" not in sql and ("LOCK IN SHARE MODE" in sql or "FOR SHARE" in sql)
        assert "LOCAL_ODS" not in sql and "LOCAL_DASHBOARD_CELL" not in sql
