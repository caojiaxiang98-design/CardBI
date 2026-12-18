"""Strict codecs for frozen report JSON presentation payloads."""

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from typing import Any, Mapping, cast

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FactDimensions
from cardbi.contracts.report_input import (
    CapabilityState,
    DateWindow,
    DependencyVersion,
    SafeCode,
    SnapshotContractError,
)
from cardbi.contracts.report_metrics import MetricValue, ReportFilters, ReportRequest
from cardbi.contracts.report_models import (
    ChapterView,
    Conclusion,
    ConclusionKind,
    CoverageCell,
    CoverageResult,
    DimensionRow,
    MetricReference,
    ModuleCapability,
    ModuleView,
    ReportViewModel,
)


def _mapping(value: object) -> Mapping[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except TypeError, ValueError:
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT) from None
    if not isinstance(value, Mapping):
        raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
    return cast(Mapping[str, Any], value)


def _window(value: object) -> DateWindow:
    item = _mapping(value)
    return DateWindow(date.fromisoformat(item["start"]), date.fromisoformat(item["end"]))


def _utc_datetime(value: object) -> datetime:
    if not isinstance(value, str):
        raise SnapshotContractError(SafeCode.INVALID_TIME)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SnapshotContractError(SafeCode.INVALID_TIME) from None
    if parsed.tzinfo is None:
        raise SnapshotContractError(SafeCode.INVALID_TIME)
    return parsed.astimezone(timezone.utc)


def _dimensions(value: object) -> FactDimensions:
    item = _mapping(value)
    return FactDimensions(
        business_date=date.fromisoformat(item["business_date"]),
        source_hour=item["source_hour"],
        institution_id=item["institution_id"],
        payment_channel_id=item["payment_channel_id"],
        owning_channel_id=item["owning_channel_id"],
        merchant_id=item["merchant_id"],
        currency=item["currency"],
        transaction_type=item["transaction_type"],
        card_type=item["card_type"],
        bin6=item["bin6"],
        three_ds_tag=item["three_ds_tag"],
        payment_type_id=item["payment_type_id"],
        response_code=item["response_code"],
    )


def _filters(value: object) -> ReportFilters:
    item = _mapping(value)
    return ReportFilters(
        window=_window(item["window"]),
        institution_ids=tuple(item["institution_ids"]),
        payment_channel_ids=tuple(item["payment_channel_ids"]),
        owning_channel_ids=tuple(item["owning_channel_ids"]),
        merchant_ids=tuple(item["merchant_ids"]),
        currencies=tuple(item["currencies"]),
        transaction_types=tuple(item["transaction_types"]),
        card_types=tuple(item["card_types"]),
        three_ds_tags=tuple(item["three_ds_tags"]),
        payment_type_ids=tuple(item["payment_type_ids"]),
    )


def _request(value: object) -> ReportRequest:
    item = _mapping(value)
    return ReportRequest(
        report_id=item["report_id"],
        window=_window(item["window"]),
        comparison_window=(
            None if item["comparison_window"] is None else _window(item["comparison_window"])
        ),
        filters=_filters(item["filters"]),
    )


def _metric(value: object) -> MetricValue:
    item = _mapping(value)
    currency = item["currency"]

    def number(raw: object) -> int | Decimal | None:
        if raw is None or type(raw) is int:
            return raw
        if isinstance(raw, str):
            return Decimal(raw)
        raise SnapshotContractError(SafeCode.INVALID_CONTRACT)

    return MetricValue(
        metric_id=item["metric_id"],
        version=item["version"],
        numerator=number(item["numerator"]),
        denominator=number(item["denominator"]),
        value=number(item["value"]),
        currency=currency,
        state=CapabilityState(item["state"]),
        reason_codes=tuple(item["reason_codes"]),
    )


def report_model_from_json(value: object) -> ReportViewModel:
    item = _mapping(value)
    coverage_wire = _mapping(item["coverage"])
    coverage_cells = []
    for raw in coverage_wire["cells"]:
        cell = _mapping(raw)
        batch = _mapping(cell["batch_identity"])
        coverage_cells.append(
            CoverageCell(
                batch_identity=BatchIdentity(
                    batch["source_resource_id"],
                    batch["institution_id"],
                    date.fromisoformat(batch["business_date"]),
                ),
                input_version_id=cell["input_version_id"],
                state=CapabilityState(cell["state"]),
                reason_codes=tuple(cell["reason_codes"]),
            )
        )
    coverage = CoverageResult(
        cells=tuple(coverage_cells),
        current_complete=coverage_wire["current_complete"],
        comparison_complete=coverage_wire["comparison_complete"],
        continuous=coverage_wire["continuous"],
        reason_codes=tuple(coverage_wire["reason_codes"]),
    )
    chapters = []
    for raw_chapter in item["chapters"]:
        chapter = _mapping(raw_chapter)
        modules = []
        for raw_module in chapter["modules"]:
            module = _mapping(raw_module)
            capability = _mapping(module["capability"])
            rows = []
            for raw_row in module["rows"]:
                row = _mapping(raw_row)
                rows.append(
                    DimensionRow(
                        window=_window(row["window"]),
                        group_by=tuple(row["group_by"]),
                        dimensions=(
                            None if row["dimensions"] is None else _dimensions(row["dimensions"])
                        ),
                        metrics=tuple(_metric(metric) for metric in row["metrics"]),
                    )
                )
            modules.append(
                ModuleView(
                    module_id=module["module_id"],
                    capability=ModuleCapability(
                        module_id=capability["module_id"],
                        state=CapabilityState(capability["state"]),
                        reason_codes=tuple(capability["reason_codes"]),
                        required_fields=tuple(capability["required_fields"]),
                    ),
                    metric_references=tuple(
                        MetricReference(**_mapping(ref)) for ref in module["metric_references"]
                    ),
                    rows=tuple(rows),
                )
            )
        chapters.append(ChapterView(chapter["chapter_id"], chapter["title"], tuple(modules)))
    conclusions = []
    for raw in item["conclusions"]:
        conclusion = _mapping(raw)
        conclusions.append(
            Conclusion(
                conclusion_id=conclusion["conclusion_id"],
                kind=ConclusionKind(conclusion["kind"]),
                metric_references=tuple(
                    MetricReference(**_mapping(ref)) for ref in conclusion["metric_references"]
                ),
                window=_window(conclusion["window"]),
                limitations=tuple(conclusion["limitations"]),
            )
        )
    dependencies = tuple(DependencyVersion(**_mapping(raw)) for raw in item["metric_versions"])
    all_dependencies = tuple(
        DependencyVersion(**_mapping(raw)) for raw in item["dependency_versions"]
    )
    return ReportViewModel(
        snapshot_id=item["snapshot_id"],
        manifest_sha256=item["manifest_sha256"],
        cutoff_utc=_utc_datetime(item["cutoff_utc"]),
        request=_request(item["request"]),
        coverage=coverage,
        metric_versions=dependencies,
        dependency_versions=all_dependencies,
        chapters=tuple(chapters),
        conclusions=tuple(conclusions),
    )


__all__ = ["report_model_from_json"]
