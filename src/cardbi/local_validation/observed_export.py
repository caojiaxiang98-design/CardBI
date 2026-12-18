"""Nonformal file observations, never complete ingestion or publication authority.

This contract deliberately cannot be passed to the durable input repository.
Original response bytes are not changed to fit the complete-export contract.
"""

from dataclasses import dataclass
from datetime import date
import csv
import hashlib
import io
from pathlib import Path

from cardbi.connector.smartbi.native_result import _contradicts_success, _parse_json
from cardbi.connector.smartbi.result import _strict_nonnegative_integer
from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.deduplication import ClassificationResult, classify_rows
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS
from cardbi.ingestion.card_order2.validation import validate_raw_batch_hard_gates


class ObservedExportError(ValueError):
    def __init__(self) -> None:
        super().__init__("OBSERVED_EXPORT_INVALID")


@dataclass(frozen=True, slots=True, repr=False)
class ObservedFileResponse:
    returned_rows: int
    file_size: int
    columns: tuple[str, ...]
    resource_id: str
    authoritative_total: int | None

    @property
    def coverage(self) -> str:
        return "unverified"


def parse_observed_file_response(payload: bytes, expected_output: Path) -> ObservedFileResponse:
    """Accept native path metadata, requiring no fiction about full-day coverage."""
    if len(payload) > 65_536 or not expected_output.is_absolute():
        raise ObservedExportError()
    parsed = _parse_json(payload)
    if type(parsed) is not dict or parsed.get("ok") is not True:
        raise ObservedExportError()
    data, meta = parsed.get("data"), parsed.get("meta")
    if type(data) is not dict or type(meta) is not dict:
        raise ObservedExportError()
    if any(_contradicts_success(section) for section in (parsed, data, meta)):
        raise ObservedExportError()
    paths = tuple(data[name] for name in ("path", "outputPath") if name in data)
    if not paths or any(type(path) is not str or path != str(expected_output) for path in paths):
        raise ObservedExportError()
    count = _strict_nonnegative_integer(data.get("rowCount"))
    size = _strict_nonnegative_integer(data.get("size"))
    columns, resource = data.get("columns"), meta.get("resId")
    if (
        count is None or size is None or max(count, size) > 9_223_372_036_854_775_807
        or data.get("format") != "csv" or type(columns) is not list
        or not columns or any(type(column) is not str for column in columns)
        or type(resource) is not str or not resource
    ):
        raise ObservedExportError()
    total: int | None = None
    if "totalRows" in meta:
        total = _strict_nonnegative_integer(meta["totalRows"])
        if total is None or total != count:
            raise ObservedExportError()
    return ObservedFileResponse(count, size, tuple(columns), resource, total)


@dataclass(frozen=True, slots=True, repr=False)
class ObservedExport:
    batch: BatchIdentity
    attempt_id: str
    raw_sha256: str
    returned_rows: int
    classification: ClassificationResult


def _read_bounded(path: Path, maximum: int) -> bytes:
    if path.is_symlink():
        raise ObservedExportError()
    with path.open("rb") as stream:
        payload = stream.read(maximum + 1)
    if len(payload) > maximum:
        raise ObservedExportError()
    return payload


def load_observed_export(directory: Path, *, expected_output: Path) -> ObservedExport:
    """Read a retained successful child export without rewriting its failed attempt.

    The caller chooses a private evidence directory and the original requested
    output identity. All original byte hashes, file counts and batch hard gates
    must pass. The result has no receipt, commit status or complete-coverage flag.
    """
    try:
        raw = _read_bounded(directory / "original.csv", 128 * 1024 * 1024)
        response = _read_bounded(directory / "response.bin", 65_536)
        record = _parse_json(_read_bounded(directory / "record.json", 65_536))
        if type(record) is not dict:
            raise ObservedExportError()
        files, evidence = record["files"], record["evidence"]
        raw_sha = hashlib.sha256(raw).hexdigest()
        response_sha = hashlib.sha256(response).hexdigest()
        if (
            raw_sha != files["original.csv"]["sha256"]
            or raw_sha != evidence["raw_sha256"]
            or response_sha != files["response.bin"]["sha256"]
            or response_sha != evidence["response_sha256"]
            or len(raw) != evidence["raw_size_bytes"]
        ):
            raise ObservedExportError()
        outcome, request = record["outcome"], record["request"]
        if (
            outcome["status"] != "succeeded" or type(outcome["exit_code"]) is not int
            or outcome["exit_code"] != 0 or outcome["cleanup_confirmed"] is not True
            or outcome["active_process_count"] != 0
            or evidence["timed_out"] is not False or evidence["cancel_requested"] is not False
            or request["source"] != "card_order2.v1"
            or type(request["limit"]) is not int or request["limit"] != 0
            or request["start_date"] != request["end_date"]
        ):
            raise ObservedExportError()
        observed = parse_observed_file_response(response, expected_output)
        if observed.file_size != len(raw) or observed.resource_id != request["resource_id"]:
            raise ObservedExportError()
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        header = tuple(next(reader))
        rows = tuple(tuple(row) for row in reader)
        if (
            header != CARD_ORDER2_COLUMNS or observed.columns != header
            or len(rows) != observed.returned_rows
            or any(len(row) != len(header) for row in rows)
        ):
            raise ObservedExportError()
        batch = BatchIdentity(request["resource_id"], request["institution_id"],
                              date.fromisoformat(request["start_date"]))
        validate_raw_batch_hard_gates(batch, rows)
        classification = classify_rows(batch, tuple(
            parse_card_order2_row(index, row) for index, row in enumerate(rows, 2)
        ))
        if not classification.is_committable:
            raise ObservedExportError()
        attempt_id = record["binding"]["attempt_id"]
        if type(attempt_id) is not str or attempt_id != directory.name:
            raise ObservedExportError()
        return ObservedExport(batch, attempt_id, raw_sha, len(rows), classification)
    except ObservedExportError:
        raise
    except (OSError, ValueError, KeyError, TypeError, IndexError, UnicodeError, csv.Error):
        raise ObservedExportError() from None
