"""Reviewed qualification receipt adapter."""

from datetime import datetime, timezone
import json
from typing import cast

from sqlalchemy import Engine, text

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_input import InputSelection, SourceTimeState
from cardbi.contracts.report_snapshot import QualificationRecord


def _digest(value: str) -> bytes:
    return bytes.fromhex(value)


def _selection_payload(item: InputSelection) -> dict[str, object]:
    return {
        "source_resource_id": item.batch_identity.source_resource_id,
        "institution_id": item.batch_identity.institution_id,
        "business_date": item.batch_identity.business_date.isoformat(),
        "input_version_id": item.input_version_id,
        "run_id": item.run_id,
        "raw_sha256": item.raw_sha256,
        "accepted_content_sha256": item.accepted_content_sha256,
    }


class MySqlQualificationRepository:
    def __init__(self, engine: Engine) -> None:
        if not isinstance(engine, Engine):
            raise TypeError("engine must be a SQLAlchemy Engine")
        self._engine = engine

    def register(self, record: QualificationRecord) -> QualificationRecord:
        record.__post_init__()
        payload = json.dumps(
            [_selection_payload(item) for item in record.eligible_inputs],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._engine.begin() as connection:
            result = connection.execute(
                text("""CALL register_report_qualification(
                :qualification,:campaign,:campaign_manifest,:task7,:task9,:time_state,
                :timezone,:created,CAST(:inputs AS JSON))"""),
                {
                    "qualification": record.qualification_id,
                    "campaign": record.campaign_id,
                    "campaign_manifest": _digest(record.campaign_manifest_sha256),
                    "task7": _digest(record.task7_ready_sha256),
                    "task9": _digest(record.task9_handoff_sha256),
                    "time_state": record.source_time_state.value,
                    "timezone": record.confirmed_source_timezone,
                    "created": datetime.now(timezone.utc).replace(tzinfo=None),
                    "inputs": payload,
                },
            )
            result.close()
        confirmed = self.get(record.qualification_id)
        if confirmed != record:
            raise ValueError("qualification.commit_unknown")
        return confirmed

    def get(self, qualification_id: str) -> QualificationRecord | None:
        with self._engine.connect() as connection:
            header = (
                connection.execute(
                    text("""SELECT campaign_id,campaign_manifest_sha256,
                task7_ready_sha256,task9_handoff_sha256,source_time_state,
                confirmed_source_timezone FROM report_input_qualification
                WHERE qualification_id=:qualification"""),
                    {
                        "qualification": qualification_id,
                    },
                )
                .mappings()
                .first()
            )
            if header is None:
                return None
            rows = (
                connection.execute(
                    text("""SELECT source_resource_id,institution_id,
                business_date,input_version_id,run_id,raw_sha256,accepted_content_sha256
                FROM report_qualification_input WHERE qualification_id=:qualification
                ORDER BY source_resource_id,institution_id,business_date"""),
                    {
                        "qualification": qualification_id,
                    },
                )
                .mappings()
                .all()
            )
        selections = tuple(
            InputSelection(
                batch_identity=BatchIdentity(
                    cast(str, row["source_resource_id"]),
                    cast(str, row["institution_id"]),
                    row["business_date"],
                ),
                input_version_id=cast(bytes, row["input_version_id"]).hex(),
                run_id=cast(str, row["run_id"]),
                raw_sha256=cast(bytes, row["raw_sha256"]).hex(),
                accepted_content_sha256=cast(bytes, row["accepted_content_sha256"]).hex(),
            )
            for row in rows
        )
        return QualificationRecord(
            qualification_id=qualification_id,
            campaign_id=cast(str, header["campaign_id"]),
            campaign_manifest_sha256=cast(bytes, header["campaign_manifest_sha256"]).hex(),
            task7_ready_sha256=cast(bytes, header["task7_ready_sha256"]).hex(),
            task9_handoff_sha256=cast(bytes, header["task9_handoff_sha256"]).hex(),
            eligible_inputs=selections,
            source_time_state=SourceTimeState(cast(str, header["source_time_state"])),
            confirmed_source_timezone=cast(str | None, header["confirmed_source_timezone"]),
        )


__all__ = ["MySqlQualificationRepository"]
