"""Nonformal multi-unit report over authenticated retained file observations."""

from datetime import UTC, datetime
from contextlib import nullcontext
from hashlib import sha256
import json
from pathlib import Path
import re
from collections import defaultdict
from typing import Any

from cardbi.local_validation.observed_export import ObservedExport
from cardbi.local_validation.observed_report import _field, _metrics, _summary, build_observed_report
from cardbi.local_validation.observed_rendering import render_observed_report
from cardbi.local_validation.settings import LocalSettings


def _wire(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def build_run_report(units: tuple[ObservedExport, ...]) -> dict[str, Any]:
    if not units or len({unit.batch for unit in units}) != len(units):
        raise ValueError("INVALID_RUN_INPUTS")
    seen: set[tuple[str, str, str]] = set()
    records = []
    for unit in units:
        if not unit.classification.is_committable:
            raise ValueError("INVALID_RUN_INPUTS")
        for row in unit.classification.accepted_records:
            key = (unit.batch.source_resource_id, unit.batch.institution_id, row.system_trace_no)
            if key in seen:
                raise ValueError("CROSS_UNIT_CONFLICT")
            seen.add(key)
            records.append(row)
    first = units[0]
    model = build_observed_report((), first.batch, raw_sha256=first.raw_sha256,
                                  attempt_id=first.attempt_id, raw_count=0,
                                  duplicate_count=0, conflict_count=0, quarantined_count=0)
    ordered = sorted(units, key=lambda unit: (unit.batch.business_date, unit.batch.institution_id))
    manifest = [{"institution_id": unit.batch.institution_id,
                 "business_date": unit.batch.business_date.isoformat(),
                 "source": unit.batch.source_resource_id, "attempt_id": unit.attempt_id,
                 "raw_sha256": unit.raw_sha256} for unit in ordered]
    dates = [unit.batch.business_date.isoformat() for unit in ordered]
    institutions = sorted({unit.batch.institution_id for unit in ordered})
    model["scope"] = {"start_date": min(dates), "end_date": max(dates),
                      "institution_ids": institutions}
    model["provenance"] = {
        "business_date": min(dates) if min(dates) == max(dates) else f"{min(dates)} 至 {max(dates)}",
        "institution_id": " / ".join(institutions), "units": manifest,
        "input_manifest_sha256": sha256(_wire(manifest)).hexdigest(),
    }
    model["quality"] = {
        "raw_count": sum(unit.returned_rows for unit in units),
        "accepted_count": len(records),
        "duplicate_count": sum(unit.classification.duplicate_count for unit in units),
        "conflict_count": 0, "quarantined_count": 0,
    }
    model["generated_at_utc"] = datetime.now(UTC).isoformat()
    model["by_currency"], model["slices"] = {}, {}
    for currency in sorted({row.currency for row in records}):
        selected = tuple(row for row in records if row.currency == currency)
        model["by_currency"][currency] = _bounded_summary(selected, currency)
        model["slices"][currency] = {
            channel: _bounded_summary(tuple(row for row in selected if _field(row, "支付通道id") == channel),
                              currency)
            for channel in sorted({_field(row, "支付通道id") for row in selected})
        }
    return model


def _bounded_summary(records: Any, currency: str) -> dict[str, Any]:
    result = _summary(records, currency)
    merchants: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for row in records:
        mid = _field(row, "商户号")
        if _field(row, "交易类型") == "消费" and mid.strip() and mid != "unknown":
            merchants[(row.institution_id, mid)].append(row)
    result["groups"]["merchant"] = [
        {"key": json.dumps([institution, mid], ensure_ascii=False),
         "name": institution + " / " + mid, "metrics": _metrics(tuple(rows), currency)}
        for (institution, mid), rows in sorted(merchants.items())
    ]
    # Display Top10/24 hours from bounded aggregates, not all identifiers in a file.
    for dimension, rows in result["groups"].items():
        if dimension != "source_hour":
            result["groups"][dimension] = sorted(
                rows, key=lambda row: (-row["metrics"]["consumption.terminal_count"]["value"],
                                      row["key"]))[:100]
    result["group_display_limit"] = 100
    return result


def write_run_report(root: Path, run_id: str, units: tuple[ObservedExport, ...], *,
                     settings: LocalSettings | None = None) -> str:
    if re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise ValueError("INVALID_RUN_ID")
    model = build_run_report(units)
    payload = _wire(model)
    identity = sha256(payload).hexdigest()
    html = render_observed_report(model)
    limit = settings.policy.max_html_bytes if settings is not None else 20 * 1024 * 1024
    if len(payload) > 16 * 1024 * 1024 or len(html) > limit:
        raise ValueError("REPORT_TOO_LARGE")
    if settings is not None and root != settings.report_root:
        raise ValueError("INVALID_REPORT_ROOT")
    path = root / ("local-run-" + run_id)
    manifest = _wire({"schema": "cardbi.local-run-report.v1", "run_id": run_id,
                      "report_id": identity, "coverage": "unverified",
                      "html_sha256": sha256(html).hexdigest()})
    from cardbi.local_validation.storage import reserve_local_retained_capacity
    budget = reserve_local_retained_capacity(settings, reserve_bytes=len(payload) + len(html) + len(manifest)) \
        if settings is not None else nullcontext(None)
    with budget as capacity:
        path.mkdir(exist_ok=False)
        for name, content in (("observations.json", payload), ("report.html", html),
                              ("manifest.json", manifest)):
            if capacity is not None:
                capacity.before_write(len(content))
            with (path / name).open("xb") as stream:
                stream.write(content)
    return identity


def read_run_report(root: Path, run_id: str, report_id: str) -> bytes:
    if re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise ValueError("INVALID_RUN_ID")
    # Reuse guarded no-link reads. The caller authenticates current ownership.
    from cardbi.local_validation.dashboard.observed_catalog import _directories, _read
    from cardbi.connector.smartbi.native_result import _parse_json

    path = root / ("local-run-" + run_id)
    with _directories(path):
        manifest = _parse_json(_read(path / "manifest.json", 65_536))
        payload = _read(path / "observations.json", 16 * 1024 * 1024)
        html = _read(path / "report.html", 20 * 1024 * 1024)
        if (type(manifest) is not dict or manifest.get("schema") != "cardbi.local-run-report.v1"
                or manifest.get("run_id") != run_id or manifest.get("report_id") != report_id
                or manifest.get("coverage") != "unverified"
                or sha256(payload).hexdigest() != report_id
                or sha256(html).hexdigest() != manifest.get("html_sha256")):
            raise ValueError("INVALID_RUN_REPORT")
        return html
