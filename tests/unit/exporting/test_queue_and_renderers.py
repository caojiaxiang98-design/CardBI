"""Synthetic fixed-snapshot export checks; all files stay under pytest tmp_path."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import os
import json
import threading
import time

import pytest

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_input import (
    CapabilityState,
    SafeCode,
    SnapshotContractError,
    _canonical,
    _wire,
)
from cardbi.exporting.queue import ExportFormat, ExportState, FileExportQueue
from cardbi.exporting.renderer import render_csv, render_html, render_pdf
from tests.helpers.published_report import synthetic_published_report


def queue(root: Path) -> FileExportQueue:
    return FileExportQueue(
        root.resolve(),
        maximum_pending_jobs=2,
        retention_seconds=60,
        maximum_output_bytes=1_000_000,
        running_timeout_seconds=60,
    )


def test_queue_claim_finish_and_digest(tmp_path: Path) -> None:
    jobs = queue(tmp_path / "exports")
    principal = Principal("synthetic-actor", ApplicationRole.ANALYST, ("000109", "unrelated-grant"))
    snapshot = synthetic_published_report().snapshot
    assert snapshot is not None
    pending = jobs.enqueue(
        principal,
        snapshot.identity.report_id,
        snapshot.identity.snapshot_id,
        ExportFormat.CSV,
        artifact_institution_ids=("000109",),
    )
    running = jobs.claim()
    assert running is not None and running.job_id == pending.job_id
    assert running.state is ExportState.RUNNING and running.claimed_at_utc is not None
    target = jobs.output_path(running)
    target.write_bytes(b"synthetic export")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    complete = jobs.finish(running, output_sha256=digest, output_size=target.stat().st_size)
    assert jobs.get(complete.job_id) == complete
    assert complete.state is ExportState.COMPLETE
    assert complete.institution_ids == ("000109",)


def test_queue_recovers_abandoned_and_removes_expired(tmp_path: Path) -> None:
    jobs = queue(tmp_path / "exports")
    principal = Principal("synthetic-actor", ApplicationRole.ANALYST, ("000109",))
    snapshot = synthetic_published_report().snapshot
    assert snapshot is not None
    pending = jobs.enqueue(
        principal,
        snapshot.identity.report_id,
        snapshot.identity.snapshot_id,
        ExportFormat.HTML,
        artifact_institution_ids=("000109",),
    )
    running = jobs.claim()
    assert running is not None
    old_time = datetime.now(UTC) - timedelta(minutes=2)
    old = old_time.isoformat().replace("+00:00", "Z")
    requested = (old_time - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    jobs._replace(
        jobs.root / "running" / f"{running.job_id}.json",
        replace(running, requested_at_utc=requested, claimed_at_utc=old),
    )
    recovered, expired = jobs.maintain()
    assert (recovered, expired) == (1, 0)
    assert jobs.get(pending.job_id).state is ExportState.PENDING  # type: ignore[union-attr]
    recovered_job = jobs.get(pending.job_id)
    assert recovered_job is not None
    jobs._replace(
        jobs.root / "pending" / f"{recovered_job.job_id}.json",
        replace(recovered_job, expires_at_utc=old),
    )
    assert jobs.maintain() == (0, 1)
    assert jobs.get(pending.job_id) is None


def test_queue_rejects_work_beyond_the_configured_capacity(tmp_path: Path) -> None:
    jobs = queue(tmp_path / "exports")
    principal = Principal("synthetic-actor", ApplicationRole.ANALYST, ("000109",))
    snapshot = synthetic_published_report().snapshot
    assert snapshot is not None
    for output_format in (ExportFormat.CSV, ExportFormat.HTML):
        jobs.enqueue(
            principal,
            snapshot.identity.report_id,
            snapshot.identity.snapshot_id,
            output_format,
            artifact_institution_ids=("000109",),
        )
    with pytest.raises(SnapshotContractError) as caught:
        jobs.enqueue(
            principal,
            snapshot.identity.report_id,
            snapshot.identity.snapshot_id,
            ExportFormat.PDF,
            artifact_institution_ids=("000109",),
        )
    assert caught.value.code == SafeCode.LIMIT_EXCEEDED.value


def test_queue_capacity_is_atomic_under_simultaneous_enqueue(tmp_path: Path) -> None:
    jobs = FileExportQueue(
        (tmp_path / "exports").resolve(),
        maximum_pending_jobs=1,
        retention_seconds=60,
        maximum_output_bytes=1_000_000,
        running_timeout_seconds=60,
    )
    principal = Principal("synthetic-actor", ApplicationRole.ANALYST, ("000109",))
    snapshot = synthetic_published_report().snapshot
    assert snapshot is not None

    def enqueue_once() -> str:
        try:
            jobs.enqueue(
                principal,
                snapshot.identity.report_id,
                snapshot.identity.snapshot_id,
                ExportFormat.CSV,
                artifact_institution_ids=("000109",),
            )
            return "accepted"
        except SnapshotContractError as error:
            assert error.code == SafeCode.LIMIT_EXCEEDED.value
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(lambda _: enqueue_once(), range(2)))
    assert sorted(results) == ["accepted", "rejected"]
    assert len(tuple((jobs.root / "pending").glob("*.json"))) == 1


def test_corrupt_pending_metadata_is_quarantined_without_stopping_claim(tmp_path: Path) -> None:
    jobs = queue(tmp_path / "exports")
    corrupt = jobs.root / "pending" / ("a" * 32 + ".json")
    corrupt.write_bytes(b'{"truncated":')
    assert jobs.claim() is None
    assert not corrupt.exists()
    assert len(tuple((jobs.root / "corrupt").glob("*.json"))) == 1


def test_maintenance_uses_the_same_capacity_lock_as_enqueue(tmp_path: Path) -> None:
    jobs = queue(tmp_path / "exports")
    entered = threading.Event()
    finished = threading.Event()

    def maintain() -> None:
        entered.set()
        jobs.maintain()
        finished.set()

    with jobs._capacity_guard():
        thread = threading.Thread(target=maintain)
        thread.start()
        assert entered.wait(timeout=1)
        time.sleep(0.02)
        assert not finished.is_set()
    thread.join(timeout=1)
    assert finished.is_set()


@pytest.mark.parametrize("invalid_timestamp", ("not-a-timestamp", None, 1, [], {}))
def test_valid_json_with_invalid_timestamp_is_quarantined(
    tmp_path: Path, invalid_timestamp: object
) -> None:
    jobs = queue(tmp_path / "exports")
    principal = Principal("synthetic-actor", ApplicationRole.ANALYST, ("000109",))
    snapshot = synthetic_published_report().snapshot
    assert snapshot is not None
    job = jobs.enqueue(
        principal,
        snapshot.identity.report_id,
        snapshot.identity.snapshot_id,
        ExportFormat.CSV,
        artifact_institution_ids=("000109",),
    )
    path = jobs.root / "pending" / f"{job.job_id}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["expires_at_utc"] = invalid_timestamp
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert jobs.maintain() == (0, 0)
    assert not path.exists()
    assert len(tuple((jobs.root / "corrupt").glob("*.json"))) == 1


def test_quarantine_discards_orphaned_output_and_expires_metadata(tmp_path: Path) -> None:
    jobs = queue(tmp_path / "exports")
    principal = Principal("synthetic-actor", ApplicationRole.ANALYST, ("000109",))
    snapshot = synthetic_published_report().snapshot
    assert snapshot is not None
    jobs.enqueue(
        principal,
        snapshot.identity.report_id,
        snapshot.identity.snapshot_id,
        ExportFormat.CSV,
        artifact_institution_ids=("000109",),
    )
    running = jobs.claim()
    assert running is not None
    output = jobs.output_path(running)
    output.write_bytes(b"synthetic export")
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    complete = jobs.finish(running, output_sha256=digest, output_size=output.stat().st_size)
    metadata = jobs.root / "complete" / f"{complete.job_id}.json"
    payload = json.loads(metadata.read_text(encoding="utf-8"))
    payload["expires_at_utc"] = "invalid"
    metadata.write_text(json.dumps(payload), encoding="utf-8")
    assert jobs.get(complete.job_id) is None
    assert not output.exists()
    quarantined = next((jobs.root / "corrupt").glob("*.json"))
    old = datetime.now(UTC) - timedelta(minutes=2)
    os.utime(quarantined, (old.timestamp(), old.timestamp()))
    assert jobs.maintain() == (0, 1)
    assert not quarantined.exists()


def test_metadata_publication_handles_short_os_writes(tmp_path: Path, monkeypatch) -> None:
    jobs = queue(tmp_path / "exports")
    original_write = os.write
    partial_write_seen = False

    def short_first_write(descriptor: int, data: bytes) -> int:
        nonlocal partial_write_seen
        if not partial_write_seen and len(data) > 1:
            partial_write_seen = True
            return original_write(descriptor, data[:1])
        return original_write(descriptor, data)

    monkeypatch.setattr(os, "write", short_first_write)
    jobs.audit("a" * 32, "synthetic-actor", "short-write-check")
    audit_path = next((jobs.root / "audit").glob("*.json"))
    assert json.loads(audit_path.read_text(encoding="utf-8"))["event"] == "short-write-check"
    assert partial_write_seen


def test_csv_and_html_bind_snapshot_cutoff_coverage_and_dependencies(tmp_path: Path) -> None:
    published = synthetic_published_report()
    assert published.snapshot is not None
    csv_target = tmp_path / "report.csv"
    html_target = tmp_path / "report.html"
    render_csv(published.snapshot, csv_target, maximum_rows=10_000)
    render_html(published.snapshot, html_target, maximum_rows=10_000)
    csv_text = csv_target.read_text(encoding="utf-8-sig")
    html_text = html_target.read_text(encoding="utf-8")
    for expected in (
        published.snapshot.identity.snapshot_id,
        published.snapshot.identity.manifest_sha256,
        published.snapshot.content_sha256,
        published.snapshot.model.cutoff_utc.isoformat().replace("+00:00", "Z"),
        "metric:consumption",
        "merchant_id=m1",
        "business_date=2020-01-01",
        "observed-consumption-summary",
        "metric_version",
    ):
        assert expected in csv_text
        assert expected in html_text
    assert "<script" not in html_text.lower()


def test_exports_include_module_level_degradation_evidence(tmp_path: Path) -> None:
    published = synthetic_published_report()
    assert published.snapshot is not None
    snapshot = published.snapshot
    chapters = []
    for chapter in snapshot.model.chapters:
        modules = []
        for module in chapter.modules:
            if module.module_id == "source-hour":
                capability = replace(
                    module.capability,
                    state=CapabilityState.DEGRADED,
                    reason_codes=(SafeCode.TIMEZONE_UNCONFIRMED.value,),
                    required_fields=("confirmed_source_timezone", "source_time_version_binding"),
                )
                module = replace(module, capability=capability)
            modules.append(module)
        chapters.append(replace(chapter, modules=tuple(modules)))
    model = replace(snapshot.model, chapters=tuple(chapters))
    digest = hashlib.sha256(
        _canonical({"domain": "cardbi.report-content.v1", "model": _wire(model)})
    ).hexdigest()
    degraded_snapshot = replace(snapshot, model=model, content_sha256=digest)
    csv_target = tmp_path / "degraded.csv"
    html_target = tmp_path / "degraded.html"
    render_csv(degraded_snapshot, csv_target, maximum_rows=10_000)
    render_html(degraded_snapshot, html_target, maximum_rows=10_000)
    for output in (
        csv_target.read_text(encoding="utf-8-sig"),
        html_target.read_text(encoding="utf-8"),
    ):
        assert "TIMEZONE_UNCONFIRMED" in output
        assert "confirmed_source_timezone" in output


def test_pdf_renders_with_approved_local_cjk_font(tmp_path: Path) -> None:
    font = Path(os.environ.get("CARDBI_TEST_PDF_FONT_PATH", "C:/Windows/Fonts/simhei.ttf"))
    if not font.is_file():
        pytest.skip("approved local PDF test font is unavailable")
    published = synthetic_published_report()
    assert published.snapshot is not None
    target = tmp_path / "report.pdf"
    second_target = tmp_path / "report-again.pdf"
    render_pdf(published.snapshot, target, maximum_rows=10_000, font_path=font.resolve())
    render_pdf(published.snapshot, second_target, maximum_rows=10_000, font_path=font.resolve())
    content = target.read_bytes()
    assert content.startswith(b"%PDF-")
    assert len(content) > 1_000
    assert content == second_target.read_bytes()


def test_pdf_wraps_long_legal_dimension_values(tmp_path: Path) -> None:
    font = Path(os.environ.get("CARDBI_TEST_PDF_FONT_PATH", "C:/Windows/Fonts/simhei.ttf"))
    if not font.is_file():
        pytest.skip("approved local PDF test font is unavailable")
    published = synthetic_published_report()
    assert published.snapshot is not None
    snapshot = published.snapshot
    chapters = []
    changed = False
    for chapter in snapshot.model.chapters:
        modules = []
        for module in chapter.modules:
            rows = []
            for row in module.rows:
                if not changed and "merchant_id" in row.group_by and row.dimensions is not None:
                    dimensions = replace(
                        row.dimensions,
                        merchant_id=row.dimensions.merchant_id + "x" * 180,
                    )
                    row = replace(row, dimensions=dimensions)
                    changed = True
                rows.append(row)
            modules.append(replace(module, rows=tuple(rows)))
        chapters.append(replace(chapter, modules=tuple(modules)))
    assert changed
    model = replace(snapshot.model, chapters=tuple(chapters))
    digest = hashlib.sha256(
        _canonical({"domain": "cardbi.report-content.v1", "model": _wire(model)})
    ).hexdigest()
    long_dimension_snapshot = replace(snapshot, model=model, content_sha256=digest)
    target = tmp_path / "long-dimension.pdf"
    render_pdf(
        long_dimension_snapshot,
        target,
        maximum_rows=10_000,
        font_path=font.resolve(),
    )
    assert target.read_bytes().startswith(b"%PDF-")
