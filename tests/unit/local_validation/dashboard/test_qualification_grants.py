"""Legacy plus dashboard combined Worker grants; no SQL/account mutation."""

import pytest

from cardbi.local_validation.dashboard import qualification_validation as v

DATABASE = "cardbi_local_validation"
ACTOR = "`cardbi_local_worker`@`localhost`"


def worker_rows():
    # Independent runtime responsibility fixture, not generated from the policy under test.
    actions = {
        "local_alembic_version": "SELECT",
        "local_artifact": "SELECT, INSERT",
        "local_control_request": "SELECT, INSERT, UPDATE",
        "local_control_value": "SELECT, INSERT",
        "local_event": "SELECT, INSERT, UPDATE (`event_id`)",
        "local_input_member": "SELECT, INSERT",
        "local_input_version": "SELECT, INSERT, UPDATE (`complete`)",
        "local_job": "SELECT, INSERT, UPDATE",
        "local_job_filter": "SELECT, INSERT, UPDATE",
        "local_job_unit": "SELECT, INSERT, UPDATE",
        "local_launch_event": "SELECT, INSERT",
        "local_ods_row_version": "SELECT, INSERT",
        "local_plan": "SELECT, INSERT, UPDATE",
        "local_report_pointer": "SELECT, INSERT, UPDATE",
        "local_report_snapshot": "SELECT, INSERT, UPDATE",
        "local_snapshot_input": "SELECT, INSERT",
        "local_source_attempt": "SELECT, INSERT, UPDATE",
        "local_source_unit": "SELECT, INSERT, UPDATE",
        "local_dashboard_archive": "SELECT, UPDATE (`state`, `lease_owner`, `lease_generation`, `lease_expires_at_utc`, `safe_error`, `view_sha256`, `artifact_id`, `artifact_sha256`, `byte_count`, `receipt_id`, `receipt_sha256`)",
        "local_dashboard_archive_audit": "SELECT",
        "local_dashboard_archive_filter": "SELECT",
        "local_dashboard_archive_institution": "SELECT",
        "local_dashboard_bucket": "SELECT, INSERT",
        "local_dashboard_build": "SELECT, INSERT, UPDATE",
        "local_dashboard_build_dependency": "SELECT, INSERT",
        "local_dashboard_build_freeze": "SELECT, INSERT",
        "local_dashboard_build_input": "SELECT, INSERT",
        "local_dashboard_build_institution": "SELECT, INSERT",
        "local_dashboard_cell": "SELECT, INSERT",
        "local_dashboard_collection_institution": "SELECT",
        "local_dashboard_collection_request": "SELECT, UPDATE",
        "local_dashboard_dataset": "SELECT, INSERT",
        "local_dashboard_dependency": "SELECT, INSERT",
        "local_dashboard_health_institution": "SELECT, INSERT",
        "local_dashboard_input": "SELECT, INSERT",
        "local_dashboard_member": "SELECT, INSERT",
        "local_dashboard_pointer": "SELECT, INSERT, UPDATE",
        "local_dashboard_publication": "SELECT, INSERT",
        "local_dashboard_worker_health": "SELECT, INSERT, UPDATE",
        "local_dashboard_run_v1": "SELECT, UPDATE",
        "local_dashboard_run_unit_v1": "SELECT, UPDATE",
        "local_dashboard_run_event_v1": "INSERT",
    }
    return tuple(f"GRANT {a} ON `{DATABASE}`.`{n}` TO {ACTOR}" for n, a in actions.items())


def names():
    return {t.name for t in v._tables()} | {"local_alembic_version"}


def test_exact_legacy_plus_dashboard_worker_accepts_column_lock_exceptions():
    assert len(v._grant_fingerprint(worker_rows(), DATABASE, names())) == 64


def test_previous_blanket_owned_schema_dml_is_not_qualification():
    with pytest.raises(ValueError):
        v._grant_fingerprint(
            (f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{DATABASE}`.* TO {ACTOR}",),
            DATABASE,
            {t.name for t in v._tables()},
        )


@pytest.mark.parametrize(
    "extra",
    [
        "GRANT SELECT, INSERT, UPDATE ON `cardbi_local_validation`.* TO " + ACTOR,
        "GRANT DELETE ON `cardbi_local_validation`.* TO " + ACTOR,
        "GRANT SELECT ON *.* TO " + ACTOR,
        "GRANT UPDATE ON `cardbi_local_validation`.`local_input_version` TO " + ACTOR,
        "GRANT UPDATE ON `cardbi_local_validation`.`local_event` TO " + ACTOR,
        "GRANT UPDATE (`raw_sha256`) ON `cardbi_local_validation`.`local_input_version` TO "
        + ACTOR,
        "GRANT UPDATE (`action`) ON `cardbi_local_validation`.`local_event` TO " + ACTOR,
        "GRANT UPDATE ON `cardbi_local_validation`.`local_input_member` TO " + ACTOR,
        "GRANT UPDATE ON `cardbi_local_validation`.`local_ods_row_version` TO " + ACTOR,
        "GRANT INSERT ON `cardbi_local_validation`.`local_dashboard_archive_audit` TO " + ACTOR,
        "GRANT UPDATE ON `cardbi_local_validation`.`local_alembic_version` TO " + ACTOR,
        "GRANT INSERT ON `other_database`.`local_dashboard_cell` TO " + ACTOR,
        "GRANT SELECT ON `cardbi_local_validation`.`unowned` TO " + ACTOR,
    ],
)
def test_no_schema_global_immutable_or_cross_role_writes(extra):
    with pytest.raises(ValueError):
        v._grant_fingerprint(worker_rows() + (extra,), DATABASE, names())


@pytest.mark.parametrize(
    "table",
    [
        "local_alembic_version",
        "local_dashboard_cell",
        "local_control_request",
        "local_input_version",
        "local_event",
    ],
)
def test_missing_required_grants_rejects_even_history_and_column_exceptions(table):
    rows = tuple(r for r in worker_rows() if f".`{table}` " not in r)
    with pytest.raises(ValueError):
        v._grant_fingerprint(rows, DATABASE, names())


@pytest.mark.parametrize(
    "table",
    [
        "local_source_unit",
        "local_source_attempt",
        "local_launch_event",
        "local_input_version",
        "local_input_member",
        "local_ods_row_version",
        "local_report_snapshot",
        "local_report_pointer",
        "local_snapshot_input",
        "local_artifact",
    ],
)
def test_read_only_source_free_manifest_cannot_qualify_actual_legacy_worker(table):
    # Retain all other permissions: missing one actual source/ingest/publish write closes qualification.
    rows = tuple(
        row.replace("SELECT, INSERT", "SELECT") if f".`{table}` " in row else row
        for row in worker_rows()
    )
    with pytest.raises(ValueError):
        v._grant_fingerprint(rows, DATABASE, names())


def test_normalized_effective_column_sets_and_grantee_identity_are_bound():
    rows = worker_rows()
    first = v._grant_fingerprint(rows, DATABASE, names())
    assert first == v._grant_fingerprint(tuple(reversed(rows)), DATABASE, names())
    for needle in ("`root`@`localhost`", "`cardbi_local_worker`@`another-host`"):
        with pytest.raises(ValueError):
            v._grant_fingerprint(rows + (rows[0].replace(ACTOR, needle),), DATABASE, names())


@pytest.mark.parametrize(
    "replacement",
    [
        "UPDATE ()",
        "UPDATE (`complete`, `complete`)",
        "UPDATE (`complete`, `raw_sha256`)",
        "SELECT (`complete`)",
        "UPDATE (`complete`) WITH GRANT OPTION",
        "DELETE",
        "ALL PRIVILEGES",
        "UPDATE (`complete`",
        "UPDATE ((`complete`))",
    ],
)
def test_closed_column_grammar_and_missing_column_permissions(replacement):
    rows = tuple(row.replace("UPDATE (`complete`)", replacement) for row in worker_rows())
    with pytest.raises(ValueError):
        v._grant_fingerprint(rows, DATABASE, names())


def test_exact_column_union_is_order_independent_but_partial_coverage_is_not_authority():
    rows = worker_rows()
    table = "`local_dashboard_archive`"
    archive = next(row for row in rows if table in row)
    base = tuple(row for row in rows if table not in row)
    columns = archive.split("UPDATE (", 1)[1].split(")", 1)[0].split(", ")
    split = tuple(
        f"GRANT UPDATE ({column}) ON `{DATABASE}`.{table} TO {ACTOR}"
        for column in reversed(columns)
    )
    select = f"GRANT SELECT ON `{DATABASE}`.{table} TO {ACTOR}"
    assert v._grant_fingerprint(rows, DATABASE, names()) == v._grant_fingerprint(
        base + (select,) + split, DATABASE, names()
    )
    with pytest.raises(ValueError):
        v._grant_fingerprint(base + (select,) + split[:-1], DATABASE, names())
    without_input_lock = tuple(row.replace(", UPDATE (`complete`)", "") for row in rows)
    with pytest.raises(ValueError):
        v._grant_fingerprint(without_input_lock, DATABASE, names())


def test_actual_collection_pump_preview_submission_emits_only_manifest_allowed_writes(monkeypatch):
    from sqlalchemy.sql.dml import Insert, Update
    from cardbi.local_validation.control_repository import MySqlLocalControlRepository
    from cardbi.local_validation.dashboard.collection import CollectionPump
    from cardbi.local_validation.dashboard.qualification_grants import WORKER_TABLE_GRANTS
    from tests.helpers.local_validation import NOW, principal
    from tests.unit.local_validation.dashboard.test_collection import durable_case, spec

    memory, jobs, store, health, authority, _, _ = durable_case(monkeypatch)
    record = store.submit(spec(), principal(), "actual-preview", "correlation")
    controls = MySqlLocalControlRepository(
        memory,
        actor_authority=authority,
        clock=lambda: NOW,
        job_repository=jobs,
    )
    # Queue-count query is orthogonal to the real submit/write path being checked.
    monkeypatch.setattr(controls, "_pending", lambda _: ())
    original = memory.execute
    writes = []

    def checked(statement, parameters=None):
        if isinstance(statement, (Insert, Update)):
            action = "INSERT" if isinstance(statement, Insert) else "UPDATE"
            writes.append((statement.table.name, action))
            assert action in WORKER_TABLE_GRANTS[statement.table.name], (
                "actual pump write missing from grant policy"
            )
        return original(statement, parameters)

    monkeypatch.setattr(memory, "execute", checked)
    pump = CollectionPump(store, controls, controls, jobs, authority, health)
    assert pump.tick(NOW)
    assert ("local_control_request", "INSERT") in writes
    assert ("local_control_value", "INSERT") in writes
    assert len(memory.tables["local_control_request"]) == 1
    assert store.get(record.request_id, principal()).control_id is not None
    assert memory.tables["local_source_attempt"] == []


@pytest.mark.parametrize(
    "drift", [None, "nullable", "weakened", "unenforced", "event-pk", "missing"]
)
def test_column_exceptions_require_live_complete_constraint_and_event_key(monkeypatch, drift):
    from types import SimpleNamespace

    seen = []

    class Catalog:
        def get_columns(self, name):
            return (
                []
                if drift == "missing"
                else [
                    {
                        "name": "complete" if name == "local_input_version" else "event_id",
                        "nullable": drift == "nullable",
                    }
                ]
            )

        def get_check_constraints(self, _):
            return [
                {
                    "name": "exact_quality",
                    "sqltext": "conflict_count=0 AND quarantined_count=0 AND complete="
                    + ("0" if drift == "weakened" else "1"),
                }
            ]

        def get_pk_constraint(self, _):
            return {"constrained_columns": ["wrong" if drift == "event-pk" else "event_id"]}

    class Connection:
        def execute(self, sql, params):
            seen.append((str(sql), params))
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(
                    all=lambda: ["NO" if drift == "unenforced" else "YES"]
                )
            )

    monkeypatch.setattr(v, "inspect", lambda _: Catalog())
    monkeypatch.setattr(
        v, "qualify_membership_shape", lambda _: seen.append("membership-shape"), raising=False
    )
    if drift is None:
        v._qualify_lock_columns(Connection())
        assert "membership-shape" in seen
        assert seen[-1][1] == {"name": "exact_quality"}
    else:
        with pytest.raises(ValueError):
            v._qualify_lock_columns(Connection())
