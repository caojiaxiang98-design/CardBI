"""Closed relational codecs for aggregate-only dataset/receipt persistence."""

from collections.abc import Mapping
from dataclasses import fields
from datetime import date, datetime
from decimal import Decimal

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FactDimensions, InputEvidence
from cardbi.contracts.report_input import (
    BuildMode,
    CapabilityState,
    DateWindow,
    DependencyVersion,
    InputSelection,
    ReportInputManifest,
    SourceTimeState,
    _reject,
    SafeCode,
)
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.local_validation.contracts import LOCAL_REPORT_INPUT_VERSION
from .contracts import DashboardScope
from .dataset_contracts import (
    DashboardCell,
    DashboardDataset,
    DatasetMember,
    VERSION,
    content_digest,
)
from .publication_contracts import (
    DatasetHeader,
    StoredDataset,
    DashboardDatasetReceipt,
    scope_digest,
)
from .schema import dashboard_metadata

Row = Mapping[str, object]
Relations = Mapping[str, tuple[Row, ...]]


def text(row: Row, key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str):
        _reject(SafeCode.INPUT_MISMATCH)
    return value


def number(row: Row, key: str) -> int:
    value = row.get(key)
    if type(value) is not int:
        _reject(SafeCode.INPUT_MISMATCH)
    return value


def day(row: Row, key: str) -> date:
    value = row.get(key)
    if type(value) is not date:
        _reject(SafeCode.INVALID_TIME)
    return value


def instant(row: Row, key: str) -> datetime:
    value = row.get(key)
    if not isinstance(value, datetime):
        _reject(SafeCode.INVALID_TIME)
    return value


def money(row: Row, key: str) -> Decimal:
    value = row.get(key)
    if not isinstance(value, Decimal):
        _reject(SafeCode.INVALID_MONEY)
    return value


def optional_text(row: Row, key: str) -> str | None:
    return None if row.get(key) is None else text(row, key)


def scope_from_rows(row: Row, institutions: tuple[str, ...]) -> DashboardScope:
    start, end = row.get("comparison_start"), row.get("comparison_end")
    if (start is None) != (end is None):
        _reject(SafeCode.INPUT_MISMATCH)
    comparison = (
        None
        if start is None
        else DateWindow(day(row, "comparison_start"), day(row, "comparison_end"))
    )
    scope = DashboardScope(
        DateWindow(day(row, "window_start"), day(row, "window_end")), comparison, institutions
    )
    if scope_digest(scope) != text(row, "scope_sha256"):
        _reject(SafeCode.INPUT_MISMATCH)
    return scope


def decode_header(row: Row, inputs: tuple[Row, ...]) -> DatasetHeader:
    if text(row, "dataset_version") != VERSION:
        _reject(SafeCode.INPUT_MISMATCH)
    if any(text(r, "snapshot_id") != text(row, "snapshot_id") for r in inputs):
        _reject(SafeCode.INPUT_MISMATCH)
    scope = scope_from_rows(row, tuple(sorted({text(r, "institution_id") for r in inputs})))
    return DatasetHeader(
        text(row, "snapshot_id"),
        text(row, "actor_ref"),
        scope,
        text(row, "dataset_sha256"),
        instant(row, "created_at_utc"),
        instant(row, "expires_at_utc"),
        number(row, "input_count"),
        number(row, "member_count"),
        number(row, "cell_count"),
        optional_text(row, "publication_receipt_id"),
        optional_text(row, "publication_receipt_sha256"),
    )


def encode(state: StoredDataset) -> dict[str, tuple[dict[str, object], ...]]:
    state.revalidate()
    h, d = state.header, state.dataset
    prefix = {"snapshot_id": d.snapshot_id}
    ids = dict(state.receipt_ids)
    w, c = d.scope.window, d.scope.comparison_window
    header: dict[str, object] = dict(
        prefix,
        actor_ref=h.actor_ref,
        dataset_version=VERSION,
        scope_sha256=scope_digest(d.scope),
        window_start=w.start,
        window_end=w.end,
        comparison_start=None if c is None else c.start,
        comparison_end=None if c is None else c.end,
        dataset_sha256=d.dataset_sha256,
        manifest_sha256=d.manifest.manifest_sha256,
        dependency_sha256=content_digest(
            "cardbi.dashboard-dependencies.v1", d.manifest.dependencies
        ),
        input_count=h.input_count,
        member_count=h.member_count,
        cell_count=h.cell_count,
        cutoff_utc=d.manifest.cutoff_utc,
        source_time_state=d.manifest.source_time_state.value,
        amount_distribution_state=d.amount_distribution_state.value,
        created_at_utc=h.created_at_utc,
        expires_at_utc=h.expires_at_utc,
        publication_receipt_id=h.staged_receipt_id,
        publication_receipt_sha256=h.staged_receipt_sha256,
    )
    inputs = []
    for e in d.evidence:
        s, unit = e.selection, e.selection.batch_identity
        inputs.append(
            dict(
                prefix,
                input_version_id=s.input_version_id,
                source=unit.source_resource_id,
                institution_id=unit.institution_id,
                business_date=unit.business_date,
                run_id=s.run_id,
                receipt_id=ids[s.input_version_id],
                raw_sha256=s.raw_sha256,
                accepted_content_sha256=s.accepted_content_sha256,
                member_sha256=e.member_sha256,
                dependency_sha256=header["dependency_sha256"],
                committed_at_utc=e.committed_at_utc,
                raw_count=e.raw_count,
                parsed_count=e.parsed_count,
                accepted_count=e.accepted_count,
                duplicate_count=e.duplicate_count,
                conflict_count=e.conflict_count,
                quarantined_count=e.quarantined_count,
                complete=int(e.complete),
            )
        )
    cells = tuple(
        dict(
            prefix,
            **{f.name: getattr(cell, f.name) for f in fields(cell) if f.name != "dimensions"},
            **{f.name: getattr(cell.dimensions, f.name) for f in fields(cell.dimensions)},
        )
        for cell in d.cells
    )
    return {
        "dataset": (header,),
        "input": tuple(inputs),
        "cell": cells,
        "member": tuple(
            dict(prefix, **{f.name: getattr(m, f.name) for f in fields(m)}) for m in d.members
        ),
        "dependency": tuple(
            dict(prefix, kind=v.kind, version=v.version, sha256=v.sha256)
            for v in d.manifest.dependencies
        ),
        "bucket": tuple(
            dict(
                prefix,
                currency=b.currency,
                edge_ordinal=i,
                lower_bound=edge,
                definition_version=b.version,
                approval_sha256=b.approval_sha256,
            )
            for b in d.bucket_definitions
            for i, edge in enumerate(b.edges)
        ),
    }


def decode(rows: Relations) -> StoredDataset:
    expected = {"dataset", "input", "cell", "member", "dependency", "bucket"}
    if set(rows) != expected:
        _reject(SafeCode.INPUT_MISMATCH)
    for name, relation in rows.items():
        allowed = set(dashboard_metadata.tables["local_dashboard_" + name].c.keys())
        if any(set(row) != allowed for row in relation):
            _reject(SafeCode.INPUT_MISMATCH)
    if len(rows["dataset"]) != 1:
        _reject(SafeCode.INPUT_MISMATCH)
    raw = rows["dataset"][0]
    header = decode_header(raw, rows["input"])
    for relation in rows.values():
        if any(text(r, "snapshot_id") != header.snapshot_id for r in relation):
            _reject(SafeCode.INPUT_MISMATCH)
    dependencies = tuple(
        DependencyVersion(text(r, "kind"), text(r, "version"), text(r, "sha256"))
        for r in rows["dependency"]
    )
    if text(raw, "dependency_sha256") != content_digest(
        "cardbi.dashboard-dependencies.v1", tuple(sorted(dependencies, key=lambda v: v.kind))
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    selected, evidence, ids = [], [], []
    for r in rows["input"]:
        if (
            text(r, "dependency_sha256") != text(raw, "dependency_sha256")
            or number(r, "complete") != 1
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        s = InputSelection(
            BatchIdentity(text(r, "source"), text(r, "institution_id"), day(r, "business_date")),
            text(r, "input_version_id"),
            text(r, "run_id"),
            text(r, "raw_sha256"),
            text(r, "accepted_content_sha256"),
        )
        selected.append(s)
        evidence.append(
            InputEvidence(
                s,
                instant(r, "committed_at_utc"),
                number(r, "raw_count"),
                number(r, "parsed_count"),
                number(r, "accepted_count"),
                number(r, "duplicate_count"),
                number(r, "conflict_count"),
                number(r, "quarantined_count"),
                text(r, "member_sha256"),
                True,
            )
        )
        ids.append((s.input_version_id, text(r, "receipt_id")))
    time_state = text(raw, "source_time_state")
    distribution = text(raw, "amount_distribution_state")
    if time_state != SourceTimeState.TIMEZONE_UNCONFIRMED.value or distribution not in (
        "available",
        "degraded",
        "unavailable",
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    manifest = ReportInputManifest(
        LOCAL_REPORT_INPUT_VERSION,
        BuildMode.LOCAL_NONFORMAL,
        tuple(selected),
        dependencies,
        instant(raw, "cutoff_utc"),
        SourceTimeState.TIMEZONE_UNCONFIRMED,
        None,
        None,
        text(raw, "manifest_sha256"),
    )
    members = tuple(
        sorted(
            (
                DatasetMember(
                    text(r, "input_version_id"),
                    text(r, "row_version_id"),
                    text(r, "canonical_digest"),
                    day(r, "business_date"),
                    text(r, "institution_id"),
                )
                for r in rows["member"]
            ),
            key=lambda m: (m.input_version_id, m.row_version_id),
        )
    )
    cells = []
    for r in rows["cell"]:
        dims = FactDimensions(
            day(r, "business_date"),
            number(r, "source_hour"),
            *(
                text(r, k)
                for k in (
                    "institution_id",
                    "payment_channel_id",
                    "owning_channel_id",
                    "merchant_id",
                    "currency",
                    "transaction_type",
                    "card_type",
                    "bin6",
                    "three_ds_tag",
                    "payment_type_id",
                    "response_code",
                )
            ),
        )
        cells.append(
            DashboardCell(
                dims,
                text(r, "bucket_label"),
                text(r, "bucket_version"),
                number(r, "success_count"),
                number(r, "failed_count"),
                money(r, "attempt_amount"),
                money(r, "success_amount"),
                text(r, "cell_id"),
            )
        )
    buckets = []
    for currency in sorted({text(r, "currency") for r in rows["bucket"]}):
        edges = sorted(
            (r for r in rows["bucket"] if text(r, "currency") == currency),
            key=lambda r: number(r, "edge_ordinal"),
        )
        if [number(r, "edge_ordinal") for r in edges] != list(range(len(edges))) or len(
            {(text(r, "definition_version"), text(r, "approval_sha256")) for r in edges}
        ) != 1:
            _reject(SafeCode.INPUT_MISMATCH)
        buckets.append(
            BucketDefinition(
                currency,
                text(edges[0], "definition_version"),
                tuple(money(r, "lower_bound") for r in edges),
                text(edges[0], "approval_sha256"),
            )
        )
    dataset = DashboardDataset(
        header.snapshot_id,
        header.scope,
        manifest,
        tuple(sorted(evidence, key=lambda e: e.selection.input_version_id)),
        members,
        tuple(sorted(cells, key=lambda c: c.cell_id)),
        tuple(buckets),
        CapabilityState(distribution),
        header.cell_count,
        header.dataset_sha256,
    )
    result = StoredDataset(header, dataset, tuple(sorted(ids)))
    result.revalidate()
    return result


def receipt_values(receipt: DashboardDatasetReceipt) -> dict[str, object]:
    return {f.name: getattr(receipt, f.name) for f in fields(receipt)}


def decode_receipt(r: Row) -> DashboardDatasetReceipt:
    if set(r) != {f.name for f in fields(DashboardDatasetReceipt)}:
        _reject(SafeCode.INPUT_MISMATCH)
    return DashboardDatasetReceipt(
        text(r, "snapshot_id"),
        text(r, "build_id"),
        text(r, "actor_ref"),
        text(r, "scope_sha256"),
        number(r, "expected_generation"),
        number(r, "generation"),
        number(r, "lease_generation"),
        text(r, "owner_sha256"),
        text(r, "receipt_id"),
        text(r, "receipt_sha256"),
        text(r, "dataset_sha256"),
        text(r, "manifest_sha256"),
        text(r, "member_sha256"),
        text(r, "dependency_sha256"),
        number(r, "input_count"),
        number(r, "member_count"),
        number(r, "cell_count"),
        number(r, "dependency_count"),
        instant(r, "published_at_utc"),
    )
