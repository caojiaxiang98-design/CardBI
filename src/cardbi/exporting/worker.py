"""One-job export worker; schedulers control concurrency and cadence."""

import hashlib
from pathlib import Path

from cardbi.contracts.access import ApplicationRole, Principal, authorize_model
from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from cardbi.contracts.report_ports import PublicationRepository
from cardbi.exporting.queue import ExportFormat, FileExportQueue
from cardbi.exporting.renderer import render_csv, render_html, render_pdf


class ExportWorker:
    def __init__(
        self,
        queue: FileExportQueue,
        publications: PublicationRepository,
        *,
        maximum_rows: int,
        pdf_font_path: Path | None,
    ) -> None:
        if maximum_rows < 1:
            raise ValueError("maximum_rows must be positive")
        self._queue = queue
        self._publications = publications
        self._maximum_rows = maximum_rows
        self._pdf_font_path = pdf_font_path

    def maintain(self) -> tuple[int, int]:
        return self._queue.maintain()

    def run_once(self) -> bool:
        job = self._queue.claim()
        if job is None:
            return False
        try:
            principal = Principal(job.actor_ref, ApplicationRole(job.role), job.institution_ids)
            published = self._publications.resolve(job.report_id, job.snapshot_id)
            if published.snapshot is None:
                raise SnapshotContractError(SafeCode.NOT_PUBLISHED)
            authorize_model(principal, published.snapshot.model)
            target = self._queue.output_path(job)
            if job.format is ExportFormat.CSV:
                render_csv(published.snapshot, target, maximum_rows=self._maximum_rows)
            elif job.format is ExportFormat.HTML:
                render_html(published.snapshot, target, maximum_rows=self._maximum_rows)
            else:
                if self._pdf_font_path is None:
                    raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
                render_pdf(
                    published.snapshot,
                    target,
                    maximum_rows=self._maximum_rows,
                    font_path=self._pdf_font_path,
                )
            size = target.stat().st_size
            if size > self._queue.maximum_output_bytes:
                target.unlink(missing_ok=True)
                raise SnapshotContractError(SafeCode.LIMIT_EXCEEDED)
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            self._queue.finish(job, output_sha256=digest, output_size=size)
        except SnapshotContractError as error:
            self._queue.fail(job, SafeCode(error.code))
        except Exception:
            self._queue.fail(job, SafeCode.BUILD_FAILED)
        return True


__all__ = ["ExportWorker"]
