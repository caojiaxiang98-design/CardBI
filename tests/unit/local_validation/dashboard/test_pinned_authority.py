"""Concrete authority/adapter regressions over synthetic files, no CLI or SQL."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import hashlib
import os
from types import SimpleNamespace

import pytest

from cardbi.connector.smartbi.runner import _open_executable_lease
from cardbi.connector.smartbi.output import ReservedOutput
from cardbi.local_validation.local_source_artifacts import (
    LocalSourceArtifactStore,
    LocalHeldSourceArtifact,
)
from cardbi.local_validation.source_authority import RecordedLocalInputSourceAuthority
from tests.unit.local_validation.test_ingestion import csv_bytes, row
from tests.unit.local_validation.test_input_repository import fixture
from tests.unit.local_validation.test_storage import synthetic_settings, safe_facts, abundant_space
from cardbi.local_validation.contracts import LocalAttemptState


def pinned_case(tmp_path, *, empty=False, distinct=False):
    original, attempt, job, events, _ = fixture(empty=empty)
    payload = csv_bytes(
        [] if empty else [row(), row(**{"系统流水号": "second"}) if distinct else row()]
    )
    response = b'{"ok":true,"synthetic":"record-authentication-seam"}'
    evidence = replace(
        original.evidence,
        raw_sha256=hashlib.sha256(payload).hexdigest(),
        raw_size_bytes=len(payload),
        response_sha256=hashlib.sha256(response).hexdigest(),
    )
    attempt = replace(attempt, state=LocalAttemptState.VALIDATED)
    settings = synthetic_settings(tmp_path)
    path = settings.evidence_root / attempt.attempt_id
    path.mkdir()
    for name, data in {
        "original.csv": payload,
        "response.bin": response,
        "record.json": b"{}",
        "receipt.json": b"{}",
    }.items():
        (path / name).write_bytes(data)

    def acl(path):
        return replace(safe_facts(path), protected=True)

    class Store(LocalSourceArtifactStore):
        @contextmanager
        def hold_recorded(self, chosen):
            assert chosen == attempt
            with _open_executable_lease(path / "original.csv") as stream:
                borrowed = ReservedOutput(path / "original.csv", os.dup(stream.fileno()))
                try:

                    def check():
                        position = stream.tell()
                        stream.seek(0)
                        assert hashlib.sha256(stream.read()).hexdigest() == evidence.raw_sha256
                        stream.seek(position)

                    held = LocalHeldSourceArtifact(stream, response, None, borrowed, check)
                    yield evidence, held
                finally:
                    borrowed.close()
                    held._active = False

    store = Store(settings, acl_reader=acl)
    authority = RecordedLocalInputSourceAuthority(
        artifact_store=store, acl_reader=acl, free_bytes=abundant_space
    )
    return authority, store, attempt, evidence, job, events, path


@pytest.mark.skipif(os.name != "nt", reason="requires actual no-write/no-delete Windows leases")
def test_pinned_authority_checks_identity_without_conversion_or_hash_and_denies_write(
    tmp_path, monkeypatch
):
    authority, store, attempt, _, _, _, path = pinned_case(tmp_path)
    assert hasattr(authority, "hold_pinned"), "bounded server-owned native capability missing"
    with authority.hold_pinned(attempt) as capability:
        assert capability.candidate.accepted_count == 1

        def forbidden(*args, **kwargs):
            pytest.fail("pinned gate must not rescan bytes or reconvert CSV")

        with monkeypatch.context() as patch:
            patch.setattr("cardbi.local_validation.local_source_artifacts._hash_stream", forbidden)
            patch.setattr(
                "cardbi.local_validation.source_authority.canonicalize_smartbi_csv", forbidden
            )
            patch.setattr(
                "cardbi.local_validation.source_authority.validate_held_local_source", forbidden
            )
            capability.assert_identity()
            with pytest.raises(OSError):
                (path / "original.csv").write_bytes(b"rewrite while held")
            with pytest.raises(OSError):
                (path / "receipt.json").rename(path / "replaced.json")
    with pytest.raises(Exception):
        capability.assert_identity()


@pytest.mark.skipif(os.name != "nt", reason="requires actual no-write/no-delete Windows leases")
@pytest.mark.parametrize(
    "empty,change",
    [
        (False, None),
        (False, "members"),
        (False, "cancel"),
        (False, "expiry"),
        (False, "zero"),
        (False, "tail"),
        (False, "last"),
        (True, None),
        (True, "first"),
        (False, "order"),
    ],
)
def test_concrete_publication_path_has_zero_expensive_work_after_build_lock(
    tmp_path, monkeypatch, empty, change
):
    """Real conversion/parser/_authenticated/_read_one/assembly, fake DB metadata.

    Artifact record lookup is synthetic; no expensive production method is stubbed.
    Both initial and final SQL gates are instrumented, not just a fake InputHolds.
    """
    from cardbi.local_validation import input_repository as ir
    from cardbi.local_validation.dashboard import input_holds as ih
    from cardbi.local_validation import source_authority as sa
    from cardbi.local_validation.dashboard.dataset import build_dataset
    from cardbi.local_validation.dashboard.contracts import DashboardScope
    from cardbi.contracts.report_input import DateWindow, canonical_manifest
    from cardbi.metrics.definitions import metric_dependencies
    from tests.helpers.local_validation import principal, NOW
    from tests.unit.local_validation.dashboard.test_dataset_publication import MemoryStore
    from cardbi.local_validation.dashboard import publication_contracts as pc
    from cardbi.local_validation.dashboard.dataset_repository import DashboardDatasetWriter
    from sqlalchemy.dialects.mysql import dialect as mysql_dialect

    authority, _, attempt, evidence, job, events, _ = pinned_case(
        tmp_path, empty=empty, distinct=change == "order"
    )
    with authority.hold(attempt) as candidate:
        receipt = ir._make_receipt(candidate, NOW)
        candidates = candidate.rows
    if change == "order":
        candidates = tuple(sorted(candidates, key=lambda r: r.row_version_id, reverse=True))
    quality = dict(
        receipt_id=receipt.receipt_id,
        input_version_id=receipt.input_version_id,
        attempt_id=attempt.attempt_id,
        **ir._reuse_values(receipt.reuse_key),
        raw_sha256=receipt.raw_sha256,
        accepted_content_sha256=receipt.accepted_content_sha256,
        member_sha256=receipt.member_sha256,
        committed_at_utc=NOW,
        raw_count=receipt.raw_count,
        parsed_count=receipt.raw_count,
        accepted_count=receipt.accepted_count,
        duplicate_count=receipt.duplicate_count,
        conflict_count=0,
        quarantined_count=0,
        complete=1,
    )
    native = dict(
        quality,
        safe_error=None,
        active_slot=None,
        source_unit_id=ir._source_id(attempt.reuse_key.launch_key),
        process_identity_sha256=events[1].process_identity_sha256,
    )
    job = dict(job, plan_id="plan", cancel_requested=False)
    plan = dict(
        plan_id="plan",
        actor_ref=attempt.confirmed_by,
        confirmed_at_utc=attempt.confirmed_at_utc,
        window_start=attempt.reuse_key.launch_key.business_date,
        window_end=attempt.reuse_key.launch_key.business_date,
        comparison_start=None,
        comparison_end=None,
        binding_generation=attempt.reuse_key.binding_generation,
        artifact_sha256=attempt.reuse_key.artifact_sha256,
        capability_sha256=attempt.reuse_key.capability_sha256,
        timeout_seconds=attempt.timeout_seconds,
        policy_version=ir.LocalPolicy().version,
    )
    unit = dict(ir._reuse_values(attempt.reuse_key), plan_id="plan")
    source = dict(
        mode="local_nonformal",
        source="card_order2.v1",
        institution_id=attempt.reuse_key.launch_key.institution_id,
        business_date=attempt.reuse_key.launch_key.business_date,
        generation=1,
    )
    rows = [
        dict(
            ir._row_values(record, attempt, 1, evidence.finished_at_utc, NOW),
            member_id=record.row_version_id,
            sequence=i + 1,
        )
        for i, record in enumerate(candidates)
    ]
    current_members = [(i + 1, r.row_version_id) for i, r in enumerate(candidates)]
    flag = SimpleNamespace(locked=False)

    def qualified(connection):
        assert not flag.locked

    monkeypatch.setattr(ih, "qualify_membership_shape", qualified)
    clock = SimpleNamespace(now=NOW + timedelta(seconds=1))
    calls = []

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def mappings(self):
            return self

        def one(self):
            assert len(self.rows) == 1
            return self.rows[0]

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

    class Connection:
        def execute(self, statement, *args):
            sql = str(statement)
            if "JOIN local_ods_row_version" in sql or "LEFT OUTER JOIN" in sql:
                calls.append(("full-members", flag.locked))
                return Result(rows)
            if "FROM local_input_member" in sql:
                assert statement._for_update_arg.read
                assert statement._limit_clause.value in (1, 2)
                from sqlalchemy.dialects.mysql import dialect

                literal = str(
                    statement.compile(dialect=dialect(), compile_kwargs={"literal_binds": True})
                )
                if "sequence = 0" in literal:
                    found = [m for m in current_members if m[0] == 0]
                elif "sequence >= " in literal:
                    found = [m for m in current_members if m[0] >= receipt.accepted_count]
                else:
                    found = current_members
                return Result(sorted(found)[: statement._limit_clause.value])
            for name, value in (
                ("local_input_version", quality),
                ("local_source_attempt", native),
                ("local_source_unit", source),
                ("local_job_unit", unit),
                ("local_plan", plan),
                ("local_job", job),
            ):
                if "FROM " + name in sql:
                    return Result([value])
            return Result([])

    connection = Connection()

    class Engine:
        dialect = mysql_dialect()

        @contextmanager
        def connect(self):
            yield connection

    repository = ir.MySqlLocalInputRepository(
        Engine(),
        source_authority=authority,
        current_reuse_key=lambda key: attempt.reuse_key,
        worker_context=lambda: None,
        clock=lambda: clock.now,
    )
    repository._ledger._attempt = lambda conn, key: attempt
    repository._ledger._receipt = lambda conn, key: receipt
    repository._events = lambda conn, key: events
    fixed = ir._assemble_bundle(
        (receipt,),
        tuple(
            ir.FixedInputRow(r, ir._selection(receipt), 1, evidence.finished_at_utc, NOW)
            for r in candidates
        ),
    )
    manifest = replace(
        fixed.manifest, dependencies=fixed.manifest.dependencies + metric_dependencies()
    )
    fixed = replace(
        fixed,
        manifest=replace(
            manifest, manifest_sha256=hashlib.sha256(canonical_manifest(manifest)).hexdigest()
        ),
    )
    scope = DashboardScope(
        DateWindow(source["business_date"], source["business_date"]),
        None,
        (source["institution_id"],),
    )
    dataset = build_dataset(fixed, scope, "a" * 64)
    context = pc.DashboardWriteContext(
        "build", principal(), "owner", 1, 0, (receipt,), NOW + timedelta(days=1)
    )

    class Store(MemoryStore):
        @contextmanager
        def transaction(self, *, write=False):
            flag.locked = False
            try:
                with super().transaction(write=write) as tx:
                    yield tx
            finally:
                flag.locked = False

        def build(self, identity, *, lock=False):
            if lock:
                flag.locked = True
            return super().build(identity, lock=lock)

        def dataset(self, header):
            calls.append(("full-relations", flag.locked))
            return super().dataset(header)

        def stage(self, state, context, encoded=None):
            super().stage(state, context, encoded)
            if change not in (None, "order"):

                def mutate():
                    if change == "members":
                        quality["member_sha256"] = "0" * 64
                    elif change in ("zero", "tail", "first"):
                        current_members.append(
                            (0 if change == "zero" else receipt.accepted_count + 1, "c" * 64)
                        )
                    elif change == "last":
                        current_members[-1] = (receipt.accepted_count, "d" * 64)
                    elif change == "cancel":
                        self.builds[context.build_id] = replace(
                            self.builds[context.build_id], state="failed"
                        )
                    else:
                        clock.now += timedelta(hours=3)

                self.before_write = mutate

    store = Store(pc, context, dataset)
    store.native = connection

    def instrument(module, name):
        original = getattr(module, name)

        def wrapped(*args, **kwargs):
            calls.append((name, flag.locked))
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapped)

    for module, name in (
        (sa, "canonicalize_smartbi_csv"),
        (sa, "validate_held_local_source"),
        (ir.MySqlLocalInputRepository, "_read_one"),
        (ih, "_assemble_bundle"),
        (pc.StoredDataset, "revalidate"),
        (pc.DashboardDatasetReceipt, "check"),
    ):
        instrument(module, name)
    writer = DashboardDatasetWriter(
        store,
        inputs=ih.DashboardInputHoldProvider(repository),
        context=lambda: context,
        clock=lambda: clock.now,
        reauthorize=lambda actor: actor,
    )
    if change in (None, "order"):
        writer.publish(dataset, 0)
    else:
        from cardbi.contracts.report_input import SnapshotContractError

        with pytest.raises(SnapshotContractError):
            writer.publish(dataset, 0)
        assert store.history == {} and store.pointers == {}
    assert any(name == "validate_held_local_source" for name, _ in calls)
    assert any(name == "_read_one" for name, _ in calls)
    assert [(name, locked) for name, locked in calls if locked] == []
