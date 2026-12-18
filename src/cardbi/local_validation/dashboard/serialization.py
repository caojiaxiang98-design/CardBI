"""Bounded strict JSON with an explicit public type/field allowlist."""

from dataclasses import fields
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
import json
from types import UnionType
from typing import cast, get_args, get_origin, get_type_hints

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_input import (
    DateWindow,
    DependencyVersion,
    SnapshotContractError,
    _canonical,
    _reject,
    decimal_text,
)
from cardbi.contracts.report_metrics import MetricValue
from cardbi.contracts.report_models import (
    ChapterView,
    Conclusion,
    CoverageCell,
    CoverageResult,
    DimensionRow,
    MetricReference,
    ModuleCapability,
    ModuleView,
)
from cardbi.local_validation.contracts import LocalMerchantKey
from .table_contracts import DashboardTable, DashboardTableRow
from .archive_contracts import DashboardArchiveStatus
from .build_contracts import BuildStatus
from .contracts import (
    ChartModel,
    ChartSeries,
    CollectionSpec,
    CollectionStatus,
    DashboardQuery,
    DashboardScope,
    DashboardSelection,
    DashboardView,
)

ALLOWLIST: dict[type[object], str] = {
    BuildStatus: "build_id state scope expires_at_utc snapshot_id version",
    DashboardArchiveStatus: (
        "archive_id state snapshot_id query_sha256 dataset_sha256 submitted_at expires_at safe_error version"
    ),
    DashboardTable: "table_id module_id label_fields rows version",
    DashboardTableRow: "window labels metrics",
    DateWindow: "start end",
    LocalMerchantKey: "institution_id merchant_id",
    DashboardScope: "window comparison_window institution_ids version",
    DashboardSelection: (
        "scope payment_channel_ids owning_channel_ids merchant_keys currencies "
        "card_types payment_type_ids three_ds_tags version"
    ),
    DashboardQuery: "snapshot_id selection version",
    ChartSeries: "series_id label metric_id metric_version currency points version",
    ChartModel: "chart_id kind state reasons categories series version",
    CollectionSpec: "scope accepted_once version",
    CollectionStatus: (
        "request_id state submitted_at consent_expires_at plan_id job_id "
        "snapshot_id safe_error version"
    ),
    DashboardView: (
        "snapshot_id dataset_sha256 query_sha256 scope coverage cutoff_utc "
        "metric_versions kpis chapters charts conclusions tables version"
    ),
    DependencyVersion: "kind version sha256",
    MetricValue: "metric_id version numerator denominator value currency state reason_codes",
    ChapterView: "chapter_id title modules",
    ModuleView: "module_id capability metric_references rows",
    ModuleCapability: "module_id state reason_codes required_fields",
    MetricReference: "metric_id version",
    DimensionRow: "window group_by dimensions metrics",
    Conclusion: "conclusion_id kind metric_references window limitations",
    CoverageResult: "cells current_complete comparison_complete continuous reason_codes",
    CoverageCell: "batch_identity input_version_id state reason_codes",
    BatchIdentity: "source_resource_id institution_id business_date",
}


def _encode(value: object) -> object:
    if type(value) in ALLOWLIST:
        value.__post_init__()  # type: ignore[attr-defined]
        return {name: _encode(getattr(value, name)) for name in ALLOWLIST[type(value)].split()}
    if value is None or type(value) in (str, int, bool):
        return value
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")
    if type(value) is date:
        return value.isoformat()
    if type(value) is Decimal:
        return decimal_text(value)
    if type(value) is tuple:
        return [_encode(item) for item in value]
    _reject()


def _decode(value: object, annotation: object) -> object:
    args = get_args(annotation)
    origin = get_origin(annotation)
    if origin is UnionType:
        for choice in args:
            try:
                return _decode(value, choice)
            except SnapshotContractError:
                pass
        _reject()
    if origin is tuple:
        if type(value) is not list:
            _reject()
        return tuple(_decode(item, args[0]) for item in cast(list[object], value))
    if isinstance(annotation, type) and annotation in ALLOWLIST:
        if type(value) is not dict:
            _reject()
        item = cast(dict[str, object], value)
        if set(item) != set(ALLOWLIST[annotation].split()):
            _reject()
        hints = get_type_hints(annotation)
        decoded = {name: _decode(child, hints[name]) for name, child in item.items()}
        init_names = {f.name for f in fields(annotation) if f.init}
        result = annotation(**{k: v for k, v in decoded.items() if k in init_names})
        if any(getattr(result, k) != v for k, v in decoded.items() if k not in init_names):
            _reject()
        return result
    if annotation is type(None) and value is None:
        return None
    if annotation in (str, int, bool) and type(value) is annotation:
        return value
    if type(value) is str and isinstance(annotation, type):
        try:
            if issubclass(annotation, StrEnum):
                return annotation(value)
            if annotation is datetime:
                return datetime.fromisoformat(value)
            if annotation is date:
                return date.fromisoformat(value)
            if annotation is Decimal:
                return Decimal(value)
        except ValueError, ArithmeticError:
            pass
    _reject()


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _reject()
        result[key] = value
    return result


def to_json(value: object) -> bytes:
    """Only registered DTO roots; no arbitrary dictionaries or subclasses."""
    if type(value) not in ALLOWLIST:
        _reject()
    return _canonical(_encode(value))


def from_json[T](payload: str | bytes, cls: type[T]) -> T:
    """Reject duplicates/unknown fields recursively and erase parser error details."""
    result: object = None
    ok = False
    try:
        if type(payload) not in (str, bytes) or len(payload) > 2 * 1024 * 1024:
            _reject()
        if cls not in ALLOWLIST:
            _reject()
        result = _decode(json.loads(payload, object_pairs_hook=_pairs), cls)
        # Validate the full reconstructed tree, including reused core types.
        _encode(result)
        ok = True
    except ValueError, TypeError, ArithmeticError, RecursionError, AttributeError:
        pass
    if not ok:
        _reject()
    return cast(T, result)
