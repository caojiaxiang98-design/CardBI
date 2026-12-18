"""MySQL adapter for the immutable report build boundary."""

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any, Mapping, Sequence, cast

from sqlalchemy import Engine, text

from cardbi.contracts.report_facts import DwdResult, FactDimensions
from cardbi.contracts.report_input import (
    BuildMode,
    ReportInputManifest,
    SafeCode,
    SnapshotContractError,
    _canonical,
    _wire,
)
from cardbi.contracts.report_metrics import DwsResult, MetricValue, ReportRequest
from cardbi.contracts.report_models import ReportViewModel
from cardbi.contracts.report_snapshot import (
    BuildEvidence,
    BuildIdentity,
    BuildStage,
    BuildState,
    FrozenSnapshot,
    ValidationProof,
    request_sha256,
    snapshot_identity,
)
from cardbi.reporting.serialization import report_model_from_json


def _digest(value: str) -> bytes:
    try:
        return bytes.fromhex(value)
    except TypeError, ValueError:
        raise SnapshotContractError(SafeCode.INVALID_DIGEST) from None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _selection_wire(selection: object) -> dict[str, object]:
    value = cast(Any, selection)
    return {
        "source_resource_id": value.batch_identity.source_resource_id,
        "institution_id": value.batch_identity.institution_id,
        "business_date": value.batch_identity.business_date.isoformat(),
        "input_version_id": value.input_version_id,
        "run_id": value.run_id,
        "raw_sha256": value.raw_sha256,
        "accepted_content_sha256": value.accepted_content_sha256,
    }


def _dimensions(value: FactDimensions) -> dict[str, object]:
    return cast(dict[str, object], _wire(value))


def _cell_identity(dimensions: FactDimensions) -> str:
    return hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.dws-cell.v1",
                "dimensions": _wire(dimensions),
            }
        )
    ).hexdigest()


def _card_group_identity(
    snapshot_id: str,
    masked_card_group: str,
    dimensions: FactDimensions,
) -> str:
    return hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.card-group-cursor.v1",
                "snapshot_id": snapshot_id,
                "masked_card_group": masked_card_group,
                "dimensions": _wire(dimensions),
            }
        )
    ).hexdigest()


def _dwd_payload(result: DwdResult, manifest_sha256: str) -> dict[str, object]:
    facts: list[dict[str, object]] = []
    lineage: list[dict[str, object]] = []
    for fact in result.facts:
        record = fact.record
        facts.append(
            {
                "fact_id": record.row_version_id,
                "row_version_id": record.row_version_id,
                "candidate_key_digest": record.candidate_key_digest,
                **_dimensions(fact.dimensions),
                "transaction_kind": fact.kind.value,
                "confirmed_event_utc": (
                    None
                    if fact.confirmed_event_utc is None
                    else fact.confirmed_event_utc.isoformat(timespec="microseconds").replace(
                        "+00:00", "Z"
                    )
                ),
                "amount": format(record.amount, ".2f"),
                "transaction_status": record.status.value,
            }
        )
        for item in fact.lineage:
            lineage.append(
                {
                    "fact_id": record.row_version_id,
                    "manifest_sha256": manifest_sha256,
                    "input_version_id": item.input_version_id,
                    "row_version_id": item.row_version_id,
                    "batch_id": item.batch_id,
                    "run_id": item.run_id,
                    "raw_sha256": item.raw_sha256,
                    "observed_at_utc": item.observed_at_utc.isoformat(
                        timespec="microseconds"
                    ).replace("+00:00", "Z"),
                    "committed_at_utc": item.committed_at_utc.isoformat(
                        timespec="microseconds"
                    ).replace("+00:00", "Z"),
                }
            )
    return {"facts": facts, "lineage": lineage}


def _dws_payload(result: DwsResult, snapshot_id: str) -> dict[str, object]:
    cells = [
        {
            "cell_sha256": _cell_identity(cell.dimensions),
            **_dimensions(cell.dimensions),
            "success_count": cell.success_count,
            "failed_count": cell.failed_count,
            "attempt_amount": format(cell.attempt_amount, ".2f"),
            "success_amount": format(cell.success_amount, ".2f"),
        }
        for cell in result.cells
    ]
    groups = [
        {
            "group_cell_sha256": _card_group_identity(
                snapshot_id,
                group.masked_card_group,
                group.cell.dimensions,
            ),
            "masked_card_group": group.masked_card_group,
            "transaction_cell_sha256": _cell_identity(group.cell.dimensions),
            "success_count": group.cell.success_count,
            "failed_count": group.cell.failed_count,
            "attempt_amount": format(group.cell.attempt_amount, ".2f"),
            "success_amount": format(group.cell.success_amount, ".2f"),
        }
        for group in result.card_groups
    ]
    return {"cells": cells, "card_groups": groups}


def _metric_columns(metric: MetricValue) -> dict[str, object]:
    value = metric.value
    count_value: int | None = value if type(value) is int else None
    money_value: str | None = (
        format(value, ".2f") if metric.currency is not None and isinstance(value, Decimal) else None
    )
    ratio_value: str | None = (
        format(value, "f") if metric.currency is None and isinstance(value, Decimal) else None
    )
    return {
        "metric_id": metric.metric_id,
        "metric_version": metric.version,
        "currency": metric.currency or "",
        "metric_state": metric.state.value,
        "count_value": count_value,
        "ratio_value": ratio_value,
        "money_value": money_value,
        "numerator_count": metric.numerator if type(metric.numerator) is int else None,
        "denominator_count": metric.denominator if type(metric.denominator) is int else None,
        "reason_codes": list(metric.reason_codes),
    }


def _ads_payload(model: ReportViewModel) -> dict[str, object]:
    modules: list[dict[str, object]] = []
    metrics: list[dict[str, object]] = []
    for chapter in model.chapters:
        for module_ordinal, module in enumerate(chapter.modules, 1):
            rows_wire = [_wire(row) for row in module.rows]
            modules.append(
                {
                    "chapter_id": chapter.chapter_id,
                    "chapter_title": chapter.title,
                    "module_id": module.module_id,
                    "module_ordinal": module_ordinal,
                    "capability_state": module.capability.state.value,
                    "reason_codes": list(module.capability.reason_codes),
                    "required_fields": list(module.capability.required_fields),
                    "metric_references": [_wire(ref) for ref in module.metric_references],
                    "rows_sha256": hashlib.sha256(_canonical(rows_wire)).hexdigest(),
                }
            )
            for row_ordinal, row in enumerate(module.rows, 1):
                dimension_values: dict[str, object] = {}
                if row.dimensions is not None:
                    dimension_values = _dimensions(row.dimensions)
                    dimension_values["dimension_currency"] = dimension_values.pop("currency")
                for metric in row.metrics:
                    metrics.append(
                        {
                            "module_id": module.module_id,
                            "row_ordinal": row_ordinal,
                            "window_start": row.window.start.isoformat(),
                            "window_end": row.window.end.isoformat(),
                            "group_by_key": ",".join(row.group_by),
                            **dimension_values,
                            **_metric_columns(metric),
                        }
                    )
    conclusions = [
        {
            "conclusion_id": item.conclusion_id,
            "conclusion_kind": item.kind.value,
            "window_start": item.window.start.isoformat(),
            "window_end": item.window.end.isoformat(),
            "metric_references": [_wire(ref) for ref in item.metric_references],
            "limitations": list(item.limitations),
        }
        for item in model.conclusions
    ]
    return {
        "modules": modules,
        "metrics": metrics,
        "conclusions": conclusions,
        "model": _wire(model),
    }


class MySqlSnapshotBuildRepository:
    """Call the frozen procedure boundary; formulas remain in pure services."""

    def __init__(self, engine: Engine, *, allow_synthetic: bool = False) -> None:
        if not isinstance(engine, Engine):
            raise TypeError("engine must be a SQLAlchemy Engine")
        self._engine = engine
        self._allow_synthetic = allow_synthetic

    def begin(self, manifest: ReportInputManifest, request: ReportRequest) -> BuildEvidence:
        manifest.__post_init__()
        request.__post_init__()
        permitted_modes = (
            {BuildMode.QUALIFIED, BuildMode.SYNTHETIC}
            if self._allow_synthetic
            else {BuildMode.QUALIFIED}
        )
        if manifest.mode not in permitted_modes:
            raise SnapshotContractError(SafeCode.UNQUALIFIED_INPUT)
        snapshot_id = snapshot_identity(manifest, request)
        request_digest = request_sha256(request)
        parameters = {
            "snapshot": _digest(snapshot_id),
            "report": request.report_id,
            "manifest": _digest(manifest.manifest_sha256),
            "request": _digest(request_digest),
            "owner": _digest(request_digest),
            "contract": manifest.contract_version,
            "mode": manifest.mode.value,
            "cutoff": manifest.cutoff_utc.replace(tzinfo=None),
            "time_state": manifest.source_time_state.value,
            "timezone": manifest.confirmed_source_timezone,
            "qualification": manifest.qualification_id,
            "created": _utc_now(),
            "inputs": _json([_selection_wire(item) for item in manifest.inputs]),
            "dependencies": _json([_wire(item) for item in manifest.dependencies]),
        }
        sql = text("""CALL begin_report_build(:snapshot,:report,:manifest,:request,:owner,
            :contract,:mode,:cutoff,:time_state,:timezone,:qualification,:created,
            CAST(:inputs AS JSON),CAST(:dependencies AS JSON))""")
        with self._engine.begin() as connection:
            result = connection.execute(sql, parameters)
            result.close()
        evidence = self.inspect_build(snapshot_id)
        if evidence is None:
            raise SnapshotContractError(SafeCode.COMMIT_UNKNOWN)
        return evidence

    def inspect_build(self, snapshot_id: str) -> BuildEvidence | None:
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text("""SELECT report_id,manifest_sha256,request_sha256,
                build_sequence,build_state,safe_failure_code FROM report_build
                WHERE snapshot_id=:snapshot"""),
                    {"snapshot": _digest(snapshot_id)},
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            stage_rows = (
                connection.execute(
                    text("""SELECT stage,stage_sha256 FROM report_build_stage
                WHERE snapshot_id=:snapshot"""),
                    {"snapshot": _digest(snapshot_id)},
                )
                .mappings()
                .all()
            )
        by_stage = {
            cast(str, item["stage"]): cast(bytes, item["stage_sha256"]).hex() for item in stage_rows
        }
        ordered = tuple(stage for stage in BuildStage if stage.value in by_stage)
        if set(by_stage) != {stage.value for stage in ordered}:
            raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
        identity = BuildIdentity(
            snapshot_id=snapshot_id,
            report_id=cast(str, row["report_id"]),
            manifest_sha256=cast(bytes, row["manifest_sha256"]).hex(),
            request_sha256=cast(bytes, row["request_sha256"]).hex(),
            build_sequence=cast(int, row["build_sequence"]),
        )
        return BuildEvidence(
            identity,
            BuildState(cast(str, row["build_state"])),
            ordered,
            tuple(by_stage[stage.value] for stage in ordered),
            cast(str | None, row["safe_failure_code"]),
        )

    def _store(
        self,
        procedure: str,
        identity: BuildIdentity,
        digest: str,
        count: int,
        payload: Mapping[str, object],
    ) -> None:
        sql = text(f"""CALL {procedure}(:snapshot,:owner,:digest,:count,
            CAST(:payload AS JSON),:completed)""")
        with self._engine.begin() as connection:
            result = connection.execute(
                sql,
                {
                    "snapshot": _digest(identity.snapshot_id),
                    "owner": _digest(identity.request_sha256),
                    "digest": _digest(digest),
                    "count": count,
                    "payload": _json(payload),
                    "completed": _utc_now(),
                },
            )
            result.close()

    def store_dwd(self, identity: BuildIdentity, result: DwdResult) -> None:
        result.__post_init__()
        self._store(
            "store_report_dwd",
            identity,
            result.facts_sha256,
            result.unique_fact_count,
            _dwd_payload(result, identity.manifest_sha256),
        )

    def store_dws(self, identity: BuildIdentity, result: DwsResult) -> None:
        result.__post_init__()
        self._store(
            "store_report_dws",
            identity,
            result.dws_sha256,
            len(result.cells),
            _dws_payload(result, identity.snapshot_id),
        )

    def store_ads(self, identity: BuildIdentity, model: ReportViewModel) -> None:
        model.__post_init__()
        content = hashlib.sha256(
            _canonical(
                {
                    "domain": "cardbi.report-content.v1",
                    "model": _wire(model),
                }
            )
        ).hexdigest()
        payload = _ads_payload(model)
        self._store(
            "store_report_ads",
            identity,
            content,
            len(cast(Sequence[object], payload["metrics"])),
            payload,
        )

    def validate(self, identity: BuildIdentity, proof: ValidationProof) -> BuildEvidence:
        proof.__post_init__()
        with self._engine.begin() as connection:
            result = connection.execute(
                text("""CALL validate_report_build(:snapshot,:owner,:dwd,:dws,
                :ads,:validation,:passed,:completed)"""),
                {
                    "snapshot": _digest(identity.snapshot_id),
                    "owner": _digest(identity.request_sha256),
                    "dwd": _digest(proof.layer_digests[0]),
                    "dws": _digest(proof.layer_digests[1]),
                    "ads": _digest(proof.layer_digests[2]),
                    "validation": _digest(proof.reconciliation_sha256),
                    "passed": proof.passed,
                    "completed": _utc_now(),
                },
            )
            result.close()
        evidence = self.inspect_build(identity.snapshot_id)
        if evidence is None:
            raise SnapshotContractError(SafeCode.COMMIT_UNKNOWN)
        return evidence

    def freeze(self, identity: BuildIdentity, proof: ValidationProof) -> FrozenSnapshot:
        proof.__post_init__()
        content = proof.layer_digests[2]
        with self._engine.begin() as connection:
            result = connection.execute(
                text("""CALL freeze_report_snapshot(:snapshot,:owner,:content,
                :frozen)"""),
                {
                    "snapshot": _digest(identity.snapshot_id),
                    "owner": _digest(identity.request_sha256),
                    "content": _digest(content),
                    "frozen": _utc_now(),
                },
            )
            result.close()
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text("""SELECT content_sha256,model_json FROM report_snapshot
                WHERE snapshot_id=:snapshot"""),
                    {
                        "snapshot": _digest(identity.snapshot_id),
                    },
                )
                .mappings()
                .first()
            )
        if row is None:
            raise SnapshotContractError(SafeCode.COMMIT_UNKNOWN)
        model = report_model_from_json(row["model_json"])
        content = cast(bytes, row["content_sha256"]).hex()
        return FrozenSnapshot(identity, content, model)

    def record_failure(self, identity: BuildIdentity, safe_code: str) -> None:
        with self._engine.begin() as connection:
            result = connection.execute(
                text("""CALL fail_report_build(:snapshot,:owner,:code,:failed)"""),
                {
                    "snapshot": _digest(identity.snapshot_id),
                    "owner": _digest(identity.request_sha256),
                    "code": safe_code,
                    "failed": _utc_now(),
                },
            )
            result.close()


__all__ = ["MySqlSnapshotBuildRepository"]
