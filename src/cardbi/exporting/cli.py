"""Scheduled export worker entry point."""

import os
from pathlib import Path
import signal
import time

from cardbi.config.database import DatabaseRole, DatabaseSettings, create_mysql_engine
from cardbi.exporting.queue import FileExportQueue
from cardbi.exporting.worker import ExportWorker
from cardbi.reporting.publication_repository import MySqlPublicationRepository


def _positive(name: str) -> int:
    value = int(os.environ[name])
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


def queue_from_env() -> FileExportQueue:
    return FileExportQueue(
        Path(os.environ["CARDBI_EXPORT_ROOT"]),
        maximum_pending_jobs=_positive("CARDBI_EXPORT_MAX_PENDING_JOBS"),
        retention_seconds=_positive("CARDBI_EXPORT_RETENTION_SECONDS"),
        maximum_output_bytes=_positive("CARDBI_EXPORT_MAX_OUTPUT_BYTES"),
        running_timeout_seconds=_positive("CARDBI_EXPORT_RUNNING_TIMEOUT_SECONDS"),
    )


def main() -> None:
    engine = create_mysql_engine(DatabaseSettings.from_env(DatabaseRole.API_READ))
    font_text = os.environ.get("CARDBI_PDF_FONT_PATH")
    worker = ExportWorker(
        queue_from_env(),
        MySqlPublicationRepository(engine),
        maximum_rows=_positive("CARDBI_EXPORT_MAX_ROWS"),
        pdf_font_path=None if not font_text else Path(font_text),
    )
    poll_seconds = _positive("CARDBI_EXPORT_POLL_SECONDS")
    stopping = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping:
        worker.maintain()
        if not worker.run_once():
            time.sleep(poll_seconds)


__all__ = ["main", "queue_from_env"]
