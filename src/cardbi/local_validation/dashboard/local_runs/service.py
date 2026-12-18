"""Authenticated local run application port; Web has no source capability."""

from pathlib import Path
from typing import Any, Protocol

from cardbi.contracts.access import Principal
from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.repository import _fail
from .report import read_run_report


class RunReads(Protocol):
    def get(self, run_id: str, actor: Principal) -> dict[str, Any]: ...
    def list(self, actor: Principal) -> tuple[dict[str, Any], ...]: ...


class RunWrites(Protocol):
    def submit(self, actor: Principal, specdict: dict[str, Any], key: str,
               retry_of: str | None = None) -> dict[str, Any]: ...


class LocalRunService:
    def __init__(self, writes: RunWrites, reads: RunReads, report_root: Path) -> None:
        self.writes, self.reads, self.report_root = writes, reads, report_root

    def submit(self, body: dict[str, Any], actor: Principal, key: str) -> dict[str, Any]:
        return self.writes.submit(actor, body, key)

    def retry(self, identity: str, body: dict[str, Any], actor: Principal,
              key: str) -> dict[str, Any]:
        if body != {"accepted_once": True}:
            _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        prior = self.reads.get(identity, actor)
        if prior["state"] not in ("failed", "unknown"):
            _fail(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED)
        spec = {"start_date": prior["window_start"], "end_date": prior["window_end"],
                "institution_ids": prior["institution_ids"], "accepted_once": True}
        return self.writes.submit(actor, spec, key, retry_of=identity)

    def get(self, identity: str, actor: Principal) -> dict[str, Any]:
        return self.reads.get(identity, actor)

    def list(self, actor: Principal) -> Any:
        return self.reads.list(actor)

    def report(self, identity: str, actor: Principal) -> bytes:
        run = self.reads.get(identity, actor)
        if run["state"] != "ready" or run["report_id"] is None:
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
        try:
            return read_run_report(self.report_root, identity, run["report_id"])
        except (OSError, ValueError, TypeError):
            _fail(LocalErrorCode.SOURCE_INCOMPLETE)
