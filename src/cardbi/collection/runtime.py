"""Run the shared scoped collector under the backend lifecycle."""

import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from cardbi.collection.repository import ACTIVE, Queue

LOG = logging.getLogger(__name__)
REPORT_FIELDS = {
    "day", "start_date", "end_date", "source_rows", "scoped_rows", "duplicates", "database_rows",
    "inserted_rows", "existing_rows", "enriched_rows", "null_counts", "zero_counts", "status",
    "source_count_basis", "batch_id", "evidence_ref", "sha256",
}


class Collector:
    def __init__(self, queue: Queue, root: Path, config: Path, ingestion_dsn: str,
                 account_key: str):
        self.queue = queue
        self.root = root
        self.config = config
        self.ingestion_dsn = ingestion_dsn
        self.account_key = account_key
        schema = queue.engine.url.database or ""
        self.lock = "cardbi:collection:" + hashlib.sha256(schema.encode()).hexdigest()[:36]

    def serve(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                with self.queue.engine.connect() as lease:
                    got = lease.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": self.lock}).scalar()
                    if got == 1:
                        try:
                            self.queue.recover()
                            self._execute_queue(lease, stop)
                        finally:
                            # A pooled connection would retain the session lock after close.
                            lease.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": self.lock})
            except SQLAlchemyError:
                LOG.warning("CardBI collection database temporarily unavailable")
            stop.wait(2)

    def _execute_queue(self, lease: Connection, stop: Event) -> None:
        while not stop.is_set():
            self._assert_lease(lease)
            unit = self.queue.claim()
            if unit is None:
                stop.wait(1)
                continue
            try:
                state, result = self._run(unit, lease)
                self._assert_lease(lease)
                self.queue.finish(unit["id"], state, result)
            except (OSError, ValueError):
                self.queue.finish(unit["id"], "needs_review", {"error": "collector_interrupted"})

    def _assert_lease(self, lease: Connection) -> None:
        valid = lease.execute(text("SELECT IS_USED_LOCK(:name)=CONNECTION_ID()"),
                              {"name": self.lock}).scalar()
        lease.commit()
        if not valid:
            raise SQLAlchemyError("Collection lease lost")

    def _run(self, unit: dict[str, Any], lease: Connection) -> tuple[str, dict[str, Any]]:
        config = self.config.read_bytes()
        if hashlib.sha256(config).hexdigest() != unit["config_digest"]:
            return "failed", {"error": "configuration_changed"}
        p = unit["parameters"]
        script = self.root / "ops/local-validation/collect-source-facts.py"
        args = [sys.executable, str(script), p["profile"], p["start_date"], "--end-date",
                p["end_date"], "--max-source-rows", str(p["max_source_rows"]),
                "--account-key", self.account_key]
        for name, value in p["scope"].items():
            args.extend(("--" + name.replace("_", "-"), value))
        child_env = dict(os.environ)
        for key in ("CARDBI_COLLECTION_DATABASE_URL", "CARDBI_COLLECTION_API_TOKEN", "CARDBI_REPORT_DATABASE_URL"):
            child_env.pop(key, None)
        child_env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
                         PYTHONFAULTHANDLER="1",
                         CARDBI_SCOPED_INGESTION_DSN=self.ingestion_dsn)
        evidence = self.root / 'raw/local-validation/console-runtime/evidence' / ('executor-' + uuid4().hex)
        evidence.mkdir(parents=True)
        with TemporaryDirectory(prefix="cardbi-job-") as temp, (evidence / 'stderr.bin').open('wb') as diagnostic:
            path = Path(temp) / "progress"
            config_path = Path(temp) / "collection.json"
            config_path.write_bytes(config)
            child_env["CARDBI_COLLECTION_PROGRESS_FILE"] = str(path)
            child_env["CARDBI_COLLECTION_CONFIG_FILE"] = str(config_path)
            with subprocess.Popen(args, cwd=self.root, env=child_env, stdout=subprocess.PIPE,
                                  stderr=diagnostic, stdin=subprocess.DEVNULL,
                                  creationflags=0x08000200 if os.name == 'nt' else 0,
                                  text=True, encoding="utf-8") as child:
                stage = "count"
                deadline = monotonic() + 1200
                try:
                    while True:
                        try:
                            output, _ = child.communicate(timeout=0.65)
                            break
                        except subprocess.TimeoutExpired:
                            if monotonic() >= deadline:
                                return "needs_review", {"error": "collector_timeout"}
                            self._assert_lease(lease)
                            if path.is_file():
                                progress = path.read_text(encoding="ascii")
                                if progress in ACTIVE and progress != stage:
                                    stage = progress
                                    self.queue.finish(unit["id"], stage)
                finally:
                    if child.poll() is None:
                        child.kill()
        (evidence / 'stdout.bin').write_bytes(output.encode('utf8'))
        (evidence / 'process.json').write_text(json.dumps({
            'pid': getattr(child, 'pid', None), 'exit_code': child.returncode, 'stage': stage,
            'creationflags': 0x08000200 if os.name == 'nt' else 0,
        }), 'utf8')
        state, result = summarize(output, child.returncode)
        if state in ('failed', 'needs_review'):
            result.update(exit_code=child.returncode, executor_evidence_ref=evidence.name)
        return state, result


def summarize(output: str, return_code: int | None) -> tuple[str, dict[str, Any]]:
    rows = [json.loads(line) for line in output.splitlines() if line.strip()]
    days = [{k: v for k, v in row.items() if k in REPORT_FIELDS}
            for row in rows if row.get("status") in ("committed", "no_records")]
    if return_code == 0 and rows and len(days) == len(rows):
        state = "completed" if any(row["status"] == "committed" for row in days) else "no_records"
        return state, {"days": days}
    last = rows[-1] if rows else {}
    stage = last.get("stage")
    detail = last.get("detail") or ""
    if not last and return_code in (3221225786, -1073741510):
        return 'needs_review', {'error': 'collector_interrupted', 'days': days}
    if last.get('error_code') == 'source_view_busy':
        return 'needs_review', dict(error='source_view_busy', stage=stage, days=days,
                                    evidence_ref=last.get('evidence_ref'))
    if last.get('error_code') == 'source_response_timeout':
        return 'needs_review', dict(error='source_response_timeout', stage=stage, days=days,
                                    evidence_ref=last.get('evidence_ref'))
    if not last or last.get("error") == "TimeoutExpired" or (
        stage in ("count", "export") and "exited with code 4" in detail
    ):
        return "needs_review", {"error": "upstream_state_unknown", "days": days}
    if last.get('error_code') in {
        'source_result_invalid', 'source_count_missing', 'source_count_invalid', 'source_count_conflict',
    }:
        return 'failed', dict(error=last['error_code'], stage=stage, days=days,
                              evidence_ref=last.get('evidence_ref'))
    if "Existing batch differs" in detail or "Existing scope differs" in detail:
        error = "source_content_changed"
    elif "total" in detail and "count" in detail:
        error = "row_count_mismatch"
    elif "duplicate" in detail or "Repeated transaction identities" in detail:
        error = "duplicate_source_rows"
    elif "export limit" in detail:
        error = "row_limit"
    else:
        error = "validation_failed" if stage == "import" else "source_failed"
    return "failed", {"error": error, "stage": stage, "days": days}
