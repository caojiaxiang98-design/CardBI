"""Read-only private observed reports, independent of collection and publication."""

from contextlib import ExitStack, contextmanager
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from typing import Any, Iterator

from cardbi.connector.smartbi.encoding import (
    _close_windows_handle, _create_windows_handle, _open_guarded_source,
)
from cardbi.connector.smartbi.native_result import _parse_json
from cardbi.contracts.access import Principal
from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.repository import LocalRepositoryError
from .collection_contracts import authorize


def _missing() -> LocalRepositoryError:
    return LocalRepositoryError(LocalErrorCode.SOURCE_INCOMPLETE, 404)


def _ordinary(path: Path, *, directory: bool) -> os.stat_result:
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        raise ValueError("INVALID_OBSERVED_ARTIFACT")
    return info


@contextmanager
def _directories(path: Path) -> Iterator[None]:
    # Pin every Windows ancestor against rename/delete while reading children.
    # Recheck after opening, as opening a directory itself can follow a reparse.
    with ExitStack() as stack:
        for parent in reversed((path, *path.parents)):
            before = _ordinary(parent, directory=True)
            if os.name == "nt":
                handle = _create_windows_handle(parent, directory=True)
                stack.callback(_close_windows_handle, handle)
            after = _ordinary(parent, directory=True)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise ValueError("INVALID_OBSERVED_ARTIFACT")
        yield


def _read(path: Path, maximum: int) -> bytes:
    before = _ordinary(path, directory=False)
    if before.st_size > maximum:
        raise ValueError("OBSERVED_ARTIFACT_TOO_LARGE")
    guard = _open_guarded_source(path)
    try:
        if (before.st_dev, before.st_ino) != (guard.initial_stat.st_dev,
                                             guard.initial_stat.st_ino):
            raise ValueError("INVALID_OBSERVED_ARTIFACT")
        data: bytes = guard.stream.read(maximum + 1)
        after = _ordinary(path, directory=False)
        if (len(data) > maximum or len(data) != before.st_size
                or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            raise ValueError("INVALID_OBSERVED_ARTIFACT")
        return data
    finally:
        guard.close()


class ObservedReportCatalog:
    """Caller supplies a current session principal on every operation.

    Hashes provide artifact consistency, not signatures against a malicious writer
    with access to the trusted private root. Never register an untrusted upload root.
    """

    def __init__(self, private_report_root: Path) -> None:
        self._root = Path(os.path.abspath(private_report_root))

    def _entries(self) -> tuple[Path, ...]:
        entries: list[Path] = []
        with os.scandir(self._root) as scan:
            for item in scan:
                if item.name.startswith("observed-"):
                    _ordinary(Path(item.path), directory=True)
                    entries.append(Path(item.path))
                    if len(entries) > 100:
                        raise ValueError("OBSERVED_CATALOG_LIMIT")
        return tuple(sorted(entries))

    def _load(self, path: Path) -> tuple[dict[str, Any], bytes]:
        with _directories(path):
            manifest = _parse_json(_read(path / "manifest.json", 64 * 1024))
            if not isinstance(manifest, dict):
                raise ValueError("INVALID_OBSERVED_ARTIFACT")
            raw = manifest.get("raw_sha256")
            if (manifest.get("schema") != "cardbi.observed-report-artifact.v1"
                    or manifest.get("review_contract") != "cardbi.observed-report-reviewed.v1"
                    or manifest.get("nonformal") is not True
                    or manifest.get("coverage") != "unverified"
                    or not isinstance(raw, str) or re.fullmatch("[0-9a-f]{64}", raw) is None):
                raise ValueError("INVALID_OBSERVED_ARTIFACT")
            payload = _read(path / "observations.json", 16 * 1024 * 1024)
            html = _read(path / "report.html", 32 * 1024 * 1024)
            model = _parse_json(payload)
            if not isinstance(model, dict):
                raise ValueError("INVALID_OBSERVED_ARTIFACT")
            provenance = model.get("provenance")
            if (manifest.get("observations_sha256") != sha256(payload).hexdigest()
                    or manifest.get("report_sha256") != sha256(html).hexdigest()
                    or model.get("schema") != "cardbi.observed-report"
                    or model.get("version") != "v1" or model.get("nonformal") is not True
                    or model.get("coverage") != "unverified"
                    or "authoritative_total" not in model or model["authoritative_total"] is not None
                    or not isinstance(provenance, dict) or provenance.get("raw_sha256") != raw):
                raise ValueError("INVALID_OBSERVED_ARTIFACT")
            institution = provenance.get("institution_id")
            day = provenance.get("business_date")
            if (not isinstance(institution, str) or not institution.strip()
                    or not isinstance(day, str) or date.fromisoformat(day).isoformat() != day):
                raise ValueError("INVALID_OBSERVED_ARTIFACT")
            # Optional manifest scope must agree; current writer binds it through model hash.
            for key in ("institution_id", "business_date"):
                if key in manifest and manifest[key] != provenance[key]:
                    raise ValueError("INVALID_OBSERVED_ARTIFACT")
            return {"report_id": sha256(path.name.encode("utf-8")).hexdigest(),
                    "business_date": day, "institution_id": institution, "coverage": "unverified",
                    "title": "NONFORMAL — observed records (coverage unverified)"}, html

    def list(self, actor: Principal) -> tuple[dict[str, Any], ...]:
        authorize(actor, ())
        results = []
        try:
            with _directories(self._root):
                for path in self._entries():
                    try:
                        entry, _ = self._load(path)
                        authorize(actor, (entry["institution_id"],))
                        results.append(entry)
                    except (OSError, ValueError, LocalRepositoryError):
                        continue
        except (OSError, ValueError):
            return ()
        return tuple(results)

    def read_html(self, report_id: str, actor: Principal) -> bytes:
        authorize(actor, ())
        if not isinstance(report_id, str) or re.fullmatch("[0-9a-f]{64}", report_id) is None:
            raise _missing() from None
        try:
            with _directories(self._root):
                for path in self._entries():
                    if sha256(path.name.encode("utf-8")).hexdigest() == report_id:
                        entry, html = self._load(path)
                        authorize(actor, (entry["institution_id"],))
                        return html
        except (OSError, ValueError):
            raise _missing() from None
        raise _missing() from None


Catalog = ObservedReportCatalog
