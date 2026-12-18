"""Read-only MySQL adapter for exact immutable historical input membership."""

from dataclasses import fields, replace
from datetime import UTC, datetime
import hashlib
from typing import cast

from sqlalchemy import Connection, Engine, RowMapping, and_, select
from sqlalchemy.exc import SQLAlchemyError

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow, InputEvidence
from cardbi.contracts.report_input import (
    InputSelection,
    ReportInputManifest,
    SafeCode,
    SnapshotContractError,
    _canonical,
    _count,
    _reject,
    verify_manifest,
)
from cardbi.ingestion.card_order2.models import TimePrecision, TransactionStatus
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_DEDUP_VERSION,
    CARD_ORDER2_PARSER_VERSION,
    CARD_ORDER2_SCHEMA_VERSION,
)
from cardbi.persistence.mapping import PersistedCardOrderVersion
from cardbi.persistence.schema import (
    ingestion_attempt,
    ingestion_batch,
    input_version,
    input_version_member,
    ods_card_order_version,
)
from cardbi.warehouse.inputs import _member_digest, validate_fixed_inputs

_PAGE_SIZE = 512  # Transport page size, not a business limit or truncation threshold.
_COUNTS = (
    "raw_count",
    "parsed_count",
    "accepted_count",
    "duplicate_count",
    "conflict_count",
    "quarantined_count",
)
_VERSIONS = {
    "schema_version": CARD_ORDER2_SCHEMA_VERSION,
    "parser_version": CARD_ORDER2_PARSER_VERSION,
    "dedup_version": CARD_ORDER2_DEDUP_VERSION,
}


def _hex(value: object) -> str:
    if not isinstance(value, (bytes, bytearray)) or len(value) != 32:
        _reject(SafeCode.INVALID_DIGEST)
    return bytes(value).hex()


def _utc_from_mysql(value: object) -> datetime:
    if not isinstance(value, datetime):
        _reject(SafeCode.INVALID_TIME)
    # MySQL DATETIME stores UTC by schema contract, without a driver tzinfo.
    if value.tzinfo is not None and value.utcoffset() != UTC.utcoffset(value):
        _reject(SafeCode.INVALID_TIME)
    return value.replace(tzinfo=UTC)


def _input_identity(selection: InputSelection, row: RowMapping) -> str:
    payload = {
        "batch_identity": {
            "source_resource_id": selection.batch_identity.source_resource_id,
            "institution_id": selection.batch_identity.institution_id,
            "business_date": selection.batch_identity.business_date.isoformat(),
        },
        "run_id": row["run_id"],
        "raw_sha256": _hex(row["raw_sha256"]),
        "accepted_content_sha256": _hex(row["accepted_content_sha256"]),
        **{name: row[name] for name in (*_COUNTS, *_VERSIONS)},
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _load_input(connection: Connection, selection: InputSelection) -> RowMapping:
    # Batch identity is stable; its mutable status and updated_at are intentionally excluded.
    row = (
        connection.execute(
            select(
                input_version,
                ingestion_batch.c.source_resource_id,
                ingestion_batch.c.institution_id,
                ingestion_batch.c.business_date,
            )
            .select_from(
                input_version.join(
                    ingestion_batch, input_version.c.batch_id == ingestion_batch.c.batch_id
                )
            )
            .where(
                input_version.c.input_version_id == bytes.fromhex(selection.input_version_id),
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        _reject(SafeCode.MISSING_EVIDENCE)
    identity = selection.batch_identity
    expected = {
        "source_resource_id": identity.source_resource_id,
        "institution_id": identity.institution_id,
        "business_date": identity.business_date,
        "run_id": selection.run_id,
        "raw_sha256": bytes.fromhex(selection.raw_sha256),
        "accepted_content_sha256": bytes.fromhex(selection.accepted_content_sha256),
        **_VERSIONS,
    }
    if any(row[name] != value for name, value in expected.items()):
        _reject(SafeCode.INPUT_MISMATCH)
    if _input_identity(selection, row) != selection.input_version_id:
        _reject(SafeCode.DIGEST_MISMATCH)
    for name in _COUNTS:
        _count(row[name])
    if row["raw_count"] != row["parsed_count"] or row["parsed_count"] != sum(
        row[name] for name in _COUNTS[2:]
    ):
        _reject(SafeCode.INVALID_COUNT)
    attempt = (
        connection.execute(
            select(ingestion_attempt).where(
                ingestion_attempt.c.batch_id == row["batch_id"],
                ingestion_attempt.c.run_id == row["run_id"],
                ingestion_attempt.c.attempt_number == row["attempt_number"],
            )
        )
        .mappings()
        .one_or_none()
    )
    if attempt is None:
        _reject(SafeCode.MISSING_EVIDENCE)
    if (
        attempt["status"] != "committed"
        or attempt["stage"] != "input_commit"
        or attempt["safe_error_code"] is not None
        or attempt["committed_input_version_id"] != row["input_version_id"]
        or attempt["finished_at_utc"] != row["committed_at_utc"]
        or attempt["started_at_utc"] > attempt["finished_at_utc"]
        or attempt["raw_sha256"] != row["raw_sha256"]
        or any(attempt[name] != row[name] for name in (*_COUNTS, *_VERSIONS))
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    return row


def _record(row: RowMapping) -> PersistedCardOrderVersion:
    payload = {
        f.name: row[f.name] for f in fields(PersistedCardOrderVersion) if f.name != "row_number"
    }
    for name in ("row_version_id", "candidate_key_digest", "canonical_digest", "raw_sha256"):
        payload[name] = _hex(payload[name])
    payload["transaction_time_utc"] = _utc_from_mysql(payload["transaction_time_utc"])
    payload["transaction_time_precision"] = TimePrecision(payload["transaction_time_precision"])
    payload["status"] = TransactionStatus(payload["status"])
    # ODS did not persist RAW row numbers. Assigned later in global immutable ID order;
    # this is a read ordinal only, never evidence of a RAW CSV line number.
    return PersistedCardOrderVersion(row_number=1, **payload)


def _read_members(
    connection: Connection, chosen: InputSelection, input_row: RowMapping
) -> list[FixedInputRow]:
    original_batch = ingestion_batch.alias("original_batch")
    original_input = input_version.alias("original_input")
    original_attempt = ingestion_attempt.alias("original_attempt")
    original_member = input_version_member.alias("original_member")
    version = ods_card_order_version
    # The original observation must itself belong to an exact committed input attempt.
    # EXISTS avoids multiplying rows when later replays recorded more evidence.
    original_is_committed = (
        select(original_input.c.input_version_id)
        .select_from(
            original_input.join(
                original_attempt,
                and_(
                    original_attempt.c.batch_id == original_input.c.batch_id,
                    original_attempt.c.run_id == original_input.c.run_id,
                    original_attempt.c.attempt_number == original_input.c.attempt_number,
                ),
            ).join(
                original_member,
                original_member.c.input_version_id == original_input.c.input_version_id,
            )
        )
        .where(
            original_input.c.batch_id == version.c.first_observed_batch_id,
            original_input.c.run_id == version.c.first_observed_run_id,
            original_input.c.raw_sha256 == version.c.raw_sha256,
            original_input.c.committed_at_utc == version.c.committed_at_utc,
            original_member.c.row_version_id == version.c.row_version_id,
            original_member.c.created_at_utc == original_input.c.committed_at_utc,
            original_attempt.c.status == "committed",
            original_attempt.c.stage == "input_commit",
            original_attempt.c.safe_error_code.is_(None),
            original_attempt.c.committed_input_version_id == original_input.c.input_version_id,
            original_attempt.c.finished_at_utc == version.c.committed_at_utc,
            original_attempt.c.started_at_utc <= original_attempt.c.finished_at_utc,
            original_attempt.c.raw_sha256 == version.c.raw_sha256,
            *(
                original_attempt.c[name] == original_input.c[name]
                for name in (*_COUNTS, *_VERSIONS)
            ),
            *(original_input.c[name] == value for name, value in _VERSIONS.items()),
        )
        .correlate(version)
        .exists()
    )
    query = (
        select(
            input_version_member.c.row_version_id.label("member_row_id"),
            input_version_member.c.created_at_utc.label("member_created_at"),
            version,
            original_batch.c.source_resource_id.label("origin_source"),
            original_batch.c.institution_id.label("origin_institution"),
            original_is_committed.label("origin_committed"),
        )
        .select_from(
            input_version_member.outerjoin(
                version, input_version_member.c.row_version_id == version.c.row_version_id
            ).outerjoin(
                original_batch, version.c.first_observed_batch_id == original_batch.c.batch_id
            )
        )
        .where(
            input_version_member.c.input_version_id == bytes.fromhex(chosen.input_version_id),
        )
    )
    rows: list[FixedInputRow] = []
    origins: set[tuple[int, str, bytes, datetime]] = set()
    after = None
    while True:
        page_query = (
            query if after is None else query.where(input_version_member.c.row_version_id > after)
        )
        page = (
            connection.execute(
                page_query.order_by(input_version_member.c.row_version_id).limit(_PAGE_SIZE)
            )
            .mappings()
            .all()
        )
        if not page:
            break
        for row in page:
            if (
                row["row_version_id"] is None
                or row["member_row_id"] != row["row_version_id"]
                or row["member_created_at"] != input_row["committed_at_utc"]
                or not row["origin_committed"]
                or row["origin_source"] != chosen.batch_identity.source_resource_id
                or row["origin_institution"] != chosen.batch_identity.institution_id
            ):
                _reject(SafeCode.MEMBER_MISMATCH)
            origin = (
                row["first_observed_batch_id"],
                row["first_observed_run_id"],
                row["raw_sha256"],
                row["committed_at_utc"],
            )
            if origin not in origins:
                durable_origin = (
                    connection.execute(
                        select(
                            original_input,
                            original_batch.c.source_resource_id,
                            original_batch.c.institution_id,
                            original_batch.c.business_date,
                        )
                        .select_from(
                            original_input.join(
                                original_batch,
                                original_input.c.batch_id == original_batch.c.batch_id,
                            )
                        )
                        .where(
                            original_input.c.batch_id == origin[0],
                            original_input.c.run_id == origin[1],
                            original_input.c.raw_sha256 == origin[2],
                            original_input.c.committed_at_utc == origin[3],
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if durable_origin is None:
                    _reject(SafeCode.MISSING_EVIDENCE)
                original_selection = InputSelection(
                    BatchIdentity(
                        durable_origin["source_resource_id"],
                        durable_origin["institution_id"],
                        durable_origin["business_date"],
                    ),
                    _hex(durable_origin["input_version_id"]),
                    durable_origin["run_id"],
                    _hex(durable_origin["raw_sha256"]),
                    _hex(durable_origin["accepted_content_sha256"]),
                )
                _load_input(connection, original_selection)
                origins.add(origin)
            rows.append(
                FixedInputRow(
                    _record(row),
                    chosen,
                    cast(int, row["first_observed_batch_id"]),
                    _utc_from_mysql(row["observed_at_utc"]),
                    _utc_from_mysql(row["committed_at_utc"]),
                )
            )
            if len(rows) > input_row["accepted_count"]:
                _reject(SafeCode.MEMBER_MISMATCH)
        after = page[-1]["member_row_id"]
    return rows


class MySqlFixedInputReader:
    """No retries, writes, source launch, latest lookup or qualification decision."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def read(self, manifest: ReportInputManifest) -> FixedInputBundle:
        verify_manifest(manifest)
        failure: SafeCode | None = None
        try:
            with self._engine.connect() as connection:
                evidence: list[InputEvidence] = []
                rows: list[FixedInputRow] = []
                for chosen in manifest.inputs:
                    durable = _load_input(connection, chosen)
                    selected_rows = _read_members(connection, chosen, durable)
                    rows.extend(selected_rows)
                    evidence.append(
                        InputEvidence(
                            chosen,
                            _utc_from_mysql(durable["committed_at_utc"]),
                            durable["raw_count"],
                            durable["parsed_count"],
                            durable["accepted_count"],
                            durable["duplicate_count"],
                            durable["conflict_count"],
                            durable["quarantined_count"],
                            _member_digest(
                                chosen.input_version_id,
                                (r.record.row_version_id for r in selected_rows),
                            ),
                            durable["raw_count"] == durable["parsed_count"],
                        )
                    )
                ordinals = {
                    row_id: index
                    for index, row_id in enumerate(
                        sorted({r.record.row_version_id for r in rows}), start=1
                    )
                }
                ordered = tuple(
                    replace(
                        r, record=replace(r.record, row_number=ordinals[r.record.row_version_id])
                    )
                    for r in sorted(
                        rows, key=lambda r: (r.selection.input_version_id, r.record.row_version_id)
                    )
                )
                bundle = FixedInputBundle(manifest, tuple(evidence), ordered)
                validate_fixed_inputs(bundle)
                return bundle
        except SnapshotContractError as error:
            failure = SafeCode(error.code)
        except SQLAlchemyError:
            failure = SafeCode.SOURCE_UNAVAILABLE
        except Exception:
            failure = SafeCode.INVALID_CONTRACT
        # Raise outside exception handling so neither __cause__ nor __context__ retains
        # a DB/driver error containing connection details or sensitive row values.
        _reject(failure or SafeCode.INVALID_CONTRACT)
