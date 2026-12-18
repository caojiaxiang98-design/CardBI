"""Controller-authored native gates; collection only, no automatic setup/SQL.

Controller injects fresh synthetic zero/nonzero PublicationCase plus a spare
FK-valid ODS row. Runtime engines remain the three approved temporary identities.
This module never provisions/cleans accounts/tables or borrows root fixtures.
"""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from threading import Event, Thread

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation import schema as s
from tests.integration.local_validation.dashboard import (
    test_dataset_publication as publication_tests,
)


@dataclass(frozen=True)
class NativeMembership:
    input_version_id: str
    spare_row_version_id: str


NATIVE_MEMBERSHIP: pytest.StashKey[NativeMembership] = pytest.StashKey()


@pytest.fixture(name="case")
def publication_case(request):
    # Reuse the exact explicit role/endpoint guard; never inherited local_schema.
    return publication_tests.case.__wrapped__(request)


@pytest.fixture
def members(request, case):
    capability = request.config.stash.get(NATIVE_MEMBERSHIP, None)
    if type(capability) is not NativeMembership:
        pytest.skip("UNRUN: controller must supply synthetic membership adversary capability")
    receipt = next(
        r for r in case.context.receipts if r.input_version_id == capability.input_version_id
    )
    return capability, receipt


def insert_extra(connection, members, sequence):
    capability, _ = members
    connection.execute(
        s.local_input_member.insert().values(
            input_version_id=capability.input_version_id,
            row_version_id=capability.spare_row_version_id,
            sequence=sequence,
        )
    )


@contextmanager
def before_final_fence(case, callback):
    fired = False

    def intercept(connection, cursor, statement, parameters, context, executemany):
        nonlocal fired
        sql = statement.upper()
        if not fired and "FROM LOCAL_DASHBOARD_BUILD" in sql and "FOR UPDATE" in sql:
            fired = True
            callback(connection)

    event.listen(case.worker, "before_cursor_execute", intercept)
    try:
        yield
        assert fired
    finally:
        event.remove(case.worker, "before_cursor_execute", intercept)


@pytest.mark.parametrize("kind", ["zero", "tail", "empty"])
def test_native_committed_member_between_full_verification_and_fence_rejects(case, members, kind):
    count = members[1].accepted_count
    assert (count == 0) == (kind == "empty"), "controller must seed exact zero/nonzero case"

    def append(connection):
        with case.worker.begin() as rival:
            insert_extra(rival, members, 0 if kind == "zero" else count + 1)

    with before_final_fence(case, append), pytest.raises(SnapshotContractError):
        case.writer().publish(case.dataset, case.context.expected_generation)
    with case.control.connect() as connection:
        from cardbi.local_validation.dashboard.schema import local_dashboard_publication

        assert (
            connection.execute(
                select(local_dashboard_publication).where(
                    local_dashboard_publication.c.snapshot_id == case.dataset.snapshot_id
                )
            ).first()
            is None
        )


def test_native_endpoint_current_reads_ignore_prior_repeatable_read_view(case, members):
    assert members[1].accepted_count > 0
    old = case.worker.execution_options(isolation_level="REPEATABLE READ")
    stale_case = replace(case, worker=old)

    def append(connection):
        assert connection.get_isolation_level() == "REPEATABLE READ"
        original = connection.execute(
            select(s.local_input_member).where(
                s.local_input_member.c.input_version_id == members[0].input_version_id
            )
        ).all()
        with case.worker.begin() as rival:
            insert_extra(rival, members, members[1].accepted_count + 1)
        assert (
            connection.execute(
                select(s.local_input_member).where(
                    s.local_input_member.c.input_version_id == members[0].input_version_id
                )
            ).all()
            == original
        )

    with before_final_fence(stale_case, append), pytest.raises(SnapshotContractError):
        stale_case.writer().publish(stale_case.dataset, stale_case.context.expected_generation)


@pytest.mark.parametrize("sequence", [0, 2])
def test_native_parent_exclusive_fence_blocks_fk_insert(case, members, sequence):
    assert members[1].accepted_count == 1
    blocked = []

    def after(connection, cursor, statement, parameters, context, executemany):
        sql = statement.upper()
        if not blocked and "FROM LOCAL_INPUT_VERSION" in sql and "FOR UPDATE" in sql:
            with case.worker.connect() as rival:
                rival.exec_driver_sql("SET SESSION innodb_lock_wait_timeout=1")
                rival.commit()
                with pytest.raises(DBAPIError) as error:
                    insert_extra(rival, members, sequence)
                assert error.value.orig.args[0] == 1205
                rival.rollback()
                blocked.append(True)

    event.listen(case.worker, "after_cursor_execute", after)
    try:
        case.writer().publish(case.dataset, case.context.expected_generation)
    finally:
        event.remove(case.worker, "after_cursor_execute", after)
    assert blocked == [True]  # publication won; no demand to reject a later insert


def test_native_uncommitted_insert_before_parent_lock_serializes_then_rejects(case, members):
    inserted, release = Event(), Event()
    errors = []

    def pending():
        try:
            with case.worker.begin() as connection:
                insert_extra(connection, members, members[1].accepted_count + 1)
                inserted.set()
                if not release.wait(10):
                    raise AssertionError("controller race synchronization timeout")
                # Main thread proceeds into the parent acquisition; commit releases FK lock.
                Event().wait(0.1)
        except BaseException as error:
            errors.append(error)

    thread = None

    def begin_pending(connection):
        nonlocal thread
        thread = Thread(target=pending, name="cardbi-publication-synthetic-race")
        thread.start()
        assert inserted.wait(10)
        release.set()

    try:
        with before_final_fence(case, begin_pending), pytest.raises(SnapshotContractError):
            case.writer().publish(case.dataset, case.context.expected_generation)
    finally:
        release.set()
        if thread is not None:
            thread.join(15)
            assert not thread.is_alive()
    assert not errors


def test_native_complete_column_exception_is_constrained_and_other_writes_denied(case, members):
    key = members[0].input_version_id
    with case.worker.connect() as connection:
        # Explicitly UPDATE(complete), not SELECT-only. No-op is a real capability.
        connection.execute(
            s.local_input_version.update()
            .where(s.local_input_version.c.input_version_id == key)
            .values(complete=True)
        )
        connection.rollback()
        for value, number in ((False, 3819), (None, 1048)):
            with pytest.raises(DBAPIError) as denied:
                connection.execute(
                    s.local_input_version.update()
                    .where(s.local_input_version.c.input_version_id == key)
                    .values(complete=value)
                )
            assert denied.value.orig.args[0] == number
            connection.rollback()
        for table in (s.local_input_member, s.local_ods_row_version):
            column = table.c.row_version_id
            # Valid no-op must be denied by privilege, not merely by an FK/CHECK.
            for statement in (table.update().values({column: column}), table.delete()):
                with pytest.raises(DBAPIError) as denied:
                    connection.execute(statement)
                assert denied.value.orig.args[0] in (1142, 1143)
                connection.rollback()
        for statement in (
            s.local_input_version.update().values(raw_sha256="0" * 64),
            s.local_input_version.delete(),
        ):
            with pytest.raises(DBAPIError) as denied:
                connection.execute(statement)
            assert denied.value.orig.args[0] in (1142, 1143)
            connection.rollback()
        assert (
            connection.execute(
                select(s.local_input_version.c.complete).where(
                    s.local_input_version.c.input_version_id == key
                )
            ).scalar_one()
            is True
        )
    for engine in (case.control, case.reader):
        with engine.connect() as connection:
            with pytest.raises(DBAPIError) as denied:
                connection.execute(
                    s.local_input_version.update()
                    .where(s.local_input_version.c.input_version_id == key)
                    .values(complete=True)
                )
            assert denied.value.orig.args[0] in (1142, 1143)
            connection.rollback()


def test_native_parent_lock_timeout_rolls_back_without_publication(case, members):
    from cardbi.local_validation.dashboard.schema import (
        local_dashboard_publication,
        local_dashboard_pointer,
    )

    with case.control.connect() as connection:
        before = connection.execute(select(local_dashboard_pointer)).all()
    with case.worker.connect() as blocker:
        blocker.execute(
            select(s.local_input_version)
            .where(s.local_input_version.c.input_version_id == members[0].input_version_id)
            .with_for_update()
        ).all()

        def timeout(connection, cursor, statement, parameters, context, executemany):
            if (
                "FROM LOCAL_INPUT_VERSION" in statement.upper()
                and "FOR UPDATE" in statement.upper()
            ):
                cursor.execute("SET SESSION innodb_lock_wait_timeout=1")

        event.listen(case.worker, "before_cursor_execute", timeout)
        try:
            with pytest.raises(DBAPIError) as denied:
                case.writer().publish(case.dataset, case.context.expected_generation)
            assert denied.value.orig.args[0] == 1205
        finally:
            event.remove(case.worker, "before_cursor_execute", timeout)
            blocker.rollback()
    with case.control.connect() as connection:
        assert connection.execute(select(local_dashboard_pointer)).all() == before
        assert (
            connection.execute(
                select(local_dashboard_publication).where(
                    local_dashboard_publication.c.snapshot_id == case.dataset.snapshot_id
                )
            ).first()
            is None
        )


def test_native_endpoint_rejects_wrong_retained_last_identity(case, members):
    assert members[1].accepted_count > 0
    with case.inputs.hold(case.context, case.dataset) as held:
        original = next(
            proof for proof in held._membership if proof.input_id == members[0].input_version_id
        )
        # Negative internal-capability test only: no publish caller can supply this.
        wrong = replace(original, last_identity=members[0].spare_row_version_id)
        with case.worker.begin() as connection:
            connection.execute(
                select(s.local_input_version)
                .where(s.local_input_version.c.input_version_id == original.input_id)
                .with_for_update()
            ).all()
            with pytest.raises(SnapshotContractError):
                wrong.check(connection)


def _assert_endpoint_plan(plan, *, zero_probe):
    safe = {field: plan[field] for field in ("key", "type", "rows", "Extra")}
    if zero_probe and safe == dict(
        key=None, type=None, rows=None, Extra="no matching row in const table"
    ):
        return  # exact missing equality key eliminated by optimizer, not a scan
    assert plan["key"] == "uq_local_input_member_input_version_id", safe
    assert plan["type"] in {"const", "ref", "range"}, safe
    assert "filesort" not in str(plan["Extra"]).lower(), safe


def test_native_endpoint_explain_uses_sequence_unique_index_and_read_committed(case, members):
    with case.worker.connect() as connection:
        assert connection.get_isolation_level() == "READ COMMITTED"
        for suffix, parameters in (
            ("AND sequence=0 LIMIT 1", {}),
            ("AND sequence>=:n ORDER BY sequence LIMIT 2", {"n": members[1].accepted_count}),
        ):
            plan = (
                connection.execute(
                    text(
                        "EXPLAIN SELECT sequence,row_version_id FROM local_input_member "
                        "WHERE input_version_id=:identity " + suffix + " FOR SHARE"
                    ),
                    {"identity": members[0].input_version_id, **parameters},
                )
                .mappings()
                .one()
            )
            _assert_endpoint_plan(plan, zero_probe=suffix == "AND sequence=0 LIMIT 1")
