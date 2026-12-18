"""Safe command-line assembly boundary for one managed SmartBI extraction unit."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from enum import IntEnum
import json
import os
import re
import time
from typing import Never
import uuid

from cardbi.config.database import DatabaseRole, DatabaseSettings, create_mysql_engine
from cardbi.connector import ExtractionRequest, ExtractionResult, ExtractionStatus
from cardbi.connector.smartbi.command import resolve_source_resource_id
from cardbi.connector.smartbi.ledger import create_mysql_extraction_ledger
from cardbi.connector.smartbi.package import RawPackagePublisher
from cardbi.connector.smartbi.bindings import existing_profile, artifact_inspector
from cardbi.connector.smartbi.service import SmartBiCliExtractor
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.contracts.batch import BatchIdentity

_SAFE_INSTITUTION = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class ExitCode(IntEnum):
    OK = 0
    INVALID_ARGUMENT = 10
    EXTRACTION_FAILED = 20
    CONFIGURATION_ERROR = 30
    INTERNAL_ERROR = 40
    INTERRUPTED = 50


class _SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("invalid arguments")


ExtractorFactory = Callable[[date], SmartBiCliExtractor]


def _parser() -> argparse.ArgumentParser:
    parser = _SafeParser(add_help=True, allow_abbrev=False)
    parser.add_argument("--source-alias", required=True)
    parser.add_argument("--institution", required=True)
    parser.add_argument("--business-date", required=True)
    return parser


def _positive_environment_integer(name: str) -> int:
    value = os.environ.get(name, "")
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise ValueError("managed environment is invalid")
    return int(value)


def _build_extractor(initial_checkpoint_date: date) -> SmartBiCliExtractor:
    settings = SmartBiSettings.from_env()
    database = DatabaseSettings.from_env(DatabaseRole.COLLECTOR)
    engine = create_mysql_engine(database)
    ledger = create_mysql_extraction_ledger(
        engine,
        initial_checkpoint_date=initial_checkpoint_date,
        max_attempts=database.retry_count + 1,
        backoff_seconds=database.retry_backoff_ms / 1000,
        sleeper=time.sleep,
    )
    publisher = RawPackagePublisher(
        staging_root=settings.staging_root,
        raw_root=settings.raw_root,
        max_data_bytes=_positive_environment_integer("CARDBI_MAX_PACKAGE_BYTES"),
    )
    return SmartBiCliExtractor(
        settings=settings,
        profile_binding=existing_profile(settings),
        artifact_inspector=artifact_inspector(settings),
        ledger=ledger,
        publisher=publisher,
        clock=lambda: datetime.now(UTC),
    )


def _safe_event(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, ensure_ascii=True, separators=(",", ":")))


def _request(alias: str, institution: str, business_date: date) -> ExtractionRequest:
    if _SAFE_INSTITUTION.fullmatch(institution) is None:
        raise ValueError("unsupported extraction unit")
    resource_id = resolve_source_resource_id(alias)
    rendered_date = business_date.isoformat()
    return ExtractionRequest(
        batch_identity=BatchIdentity(resource_id, institution, business_date),
        run_id=_new_run_id(),
        attempt=1,
        source_parameters={
            "source_alias": alias,
            "institution_id": institution,
            "start_date": rendered_date,
            "end_date": rendered_date,
        },
    )


def _new_run_id() -> str:
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    value = (int(time.time() * 1000) << 80) | (uuid.uuid4().int & ((1 << 80) - 1))
    characters: list[str] = []
    for _ in range(26):
        characters.append(alphabet[value & 31])
        value >>= 5
    return "".join(reversed(characters))


def _emit_payload(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))


def main(
    argv: Sequence[str] | None = None,
    *,
    extractor_factory: ExtractorFactory = _build_extractor,
) -> int:
    try:
        arguments = _parser().parse_args(argv)
        business_date = date.fromisoformat(arguments.business_date)
        request = _request(arguments.source_alias, arguments.institution, business_date)
    except TypeError, ValueError:
        _safe_event("EXTRACTION_REJECTED", safe_error_code="INVALID_ARGUMENT")
        return ExitCode.INVALID_ARGUMENT
    try:
        extractor = extractor_factory(business_date)
        result: ExtractionResult = extractor.extract(request)
    except KeyboardInterrupt:
        _safe_event("EXTRACTION_INTERRUPTED", run_id=request.run_id)
        return ExitCode.INTERRUPTED
    except OSError, RuntimeError, ValueError:
        _safe_event("EXTRACTION_NOT_STARTED", safe_error_code="CONFIGURATION_ERROR")
        return ExitCode.CONFIGURATION_ERROR
    except Exception:
        _safe_event("EXTRACTION_FAILED", safe_error_code="INTERNAL_ERROR")
        return ExitCode.INTERNAL_ERROR
    try:
        operational_events = extractor.operational_events(request, result)
    except Exception:
        _safe_event(
            "EXTRACTION_FAILED",
            run_id=request.run_id,
            safe_error_code="OPERATIONAL_EVENT_UNAVAILABLE",
        )
        return ExitCode.INTERNAL_ERROR
    if result.status in {ExtractionStatus.PACKAGED, ExtractionStatus.EXTRACTED}:
        for payload in operational_events:
            _emit_payload(payload)
        return ExitCode.OK
    for payload in operational_events:
        _emit_payload(payload)
    return ExitCode.EXTRACTION_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
