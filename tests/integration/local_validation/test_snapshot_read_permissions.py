"""Controller-only READ account gate; collect only in the worker.

Missing READ URL fails through the accepted role helper, never skips. The only
positive read grants needed are the five listed metadata tables. Artifact store
here is explicitly synthetic; protected-provider integration is a separate gate.
"""

import pytest
from dataclasses import replace
from sqlalchemy import event

from cardbi.local_validation.snapshot_repository import MySqlLocalSnapshotRepository
from cardbi.local_validation.repository import LocalRepositoryError
from cardbi.local_validation.serialization import local_report_envelope_to_json
from tests.helpers.local_validation import NOW, principal
from tests.integration.local_validation.test_inputs import (
    inputs_case,  # noqa: F401 -- explicit fixture registration
    inputs_dependencies,  # noqa: F401 -- explicit fixture registration
)
from tests.integration.local_validation.test_snapshots import snapshots  # noqa: F401
from tests.integration.local_validation.test_permissions import _role_engine, _denied

pytestmark = pytest.mark.integration
READ_TABLES = frozenset(
    {
        "local_report_snapshot",
        "local_snapshot_input",
        "local_artifact",
        "local_input_version",
        "local_report_pointer",
    }
)


def test_read_role_resolves_frozen_history_with_only_five_metadata_selects(
    snapshots,  # noqa: F811 -- pytest-injected imported fixture
    monkeypatch,
):
    from datetime import timedelta

    snapshots.collect_synthetic()
    writer, old, _ = snapshots.make(generation=1)
    writer.publish(old, 0)
    expected = local_report_envelope_to_json(old)
    next_writer, new, _ = snapshots.make(generation=2)
    next_writer.publish(new, 1)
    expected_html = next(
        content
        for metadata, content in snapshots.store.objects.values()
        if metadata.kind == "report-html" and metadata.snapshot_id == old.snapshot_id
    )

    def forbidden(*args, **kwargs):
        pytest.fail("historical reader attempted Worker/source/rebuild/scratch work")

    monkeypatch.setattr(snapshots.inputs, "read_fixed", forbidden)
    monkeypatch.setattr(
        "cardbi.local_validation.report_builder.LocalReportBuilder.build", forbidden
    )
    monkeypatch.setattr(
        "cardbi.local_validation.repository.MySqlLocalJobRepository._job", forbidden
    )
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("tempfile.TemporaryDirectory", forbidden)
    monkeypatch.setattr("tempfile.NamedTemporaryFile", forbidden)
    monkeypatch.setattr("cardbi.local_validation.snapshot_repository.render_local_html", forbidden)
    observed = []

    def metadata_only(connection, cursor, statement, parameters, context, executemany):
        compiled = context.compiled
        assert compiled is not None and compiled.statement.is_select
        tables = {table.name for table in compiled.statement.get_final_froms()}
        assert tables <= READ_TABLES
        observed.extend(tables)

    # Controller grants ONLY SELECT on READ_TABLES. No Worker URL or source
    # authority is supplied to the read adapter; role helper checks exact endpoint.
    with _role_engine("READ") as engine:
        event.listen(engine, "before_cursor_execute", metadata_only)
        try:
            reader = MySqlLocalSnapshotRepository(
                engine, None, snapshots.store, clock=lambda: NOW + timedelta(minutes=1)
            )
            assert (
                local_report_envelope_to_json(reader.resolve(old.snapshot_id, principal()))
                == expected
            )
            assert reader.resolve(new.snapshot_id, principal()) == new
            assert reader.resolve_html(old.snapshot_id, principal()) == expected_html
            with pytest.raises(LocalRepositoryError):
                reader.resolve_html(old.snapshot_id, replace(principal(), actor_ref="foreign"))
        finally:
            event.remove(engine, "before_cursor_execute", metadata_only)
        assert set(observed) == READ_TABLES - {"local_report_pointer"}
        with engine.connect() as connection:
            for table in (
                "local_ods_row_version",
                "local_input_member",
                "local_source_attempt",
                "local_launch_event",
                "local_job",
                "local_plan",
                "local_event",
            ):
                _denied(connection, f"SELECT * FROM {table} LIMIT 0")
                _denied(connection, f"DELETE FROM {table} WHERE 1=0")
            for table in sorted(READ_TABLES):
                _denied(connection, f"DELETE FROM {table} WHERE 1=0")
