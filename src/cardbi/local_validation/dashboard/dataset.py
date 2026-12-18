"""Side-effect-free transformation of structurally validated local fixed inputs.

This is not publication/source authority. The later writer must independently hold
and reattest authenticated receipts, retention, immutable members and fencing.
Optional bucket definitions bind via the exact shared bucket_dependency (including
its nonzero approval receipt) in the input manifest; hashes do not grant authority.
Nonconsumption cells retain their source transaction type and actual statistics;
terminal consumers must use the shared metric population contract.
"""

from collections import defaultdict
from dataclasses import fields

from cardbi.contracts.report_facts import DwdFact, FactDimensions, FixedInputBundle
from cardbi.contracts.report_input import BuildMode, SafeCode, _reject, _tuple_of
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.local_validation.dashboard.contracts import DashboardScope
from cardbi.local_validation.dashboard.dataset_contracts import (
    DashboardCell,
    DashboardDataset,
    DatasetMember,
    content_digest,
    distribution_state,
    VERSION,
)
from cardbi.metrics.buckets import assign_bucket
from cardbi.metrics.calculations import aggregate_fact_cell
from cardbi.reporting.reconciliation import validate_local_members
from cardbi.warehouse.dwd import build_dwd
from cardbi.warehouse.inputs import validate_fixed_inputs


def build_dataset(
    bundle: FixedInputBundle,
    scope: DashboardScope,
    snapshot_id: str,
    *,
    bucket_definitions: tuple[BucketDefinition, ...] = (),
) -> DashboardDataset:
    validate_fixed_inputs(bundle)
    if bundle.manifest.mode is not BuildMode.LOCAL_NONFORMAL:
        _reject(SafeCode.UNQUALIFIED_INPUT)
    _tuple_of(bucket_definitions, BucketDefinition)
    definitions = {d.currency: d for d in bucket_definitions}
    dwd = build_dwd(bundle)
    validate_local_members(bundle, dwd)
    grouped: dict[tuple[FactDimensions, str, str], list[DwdFact]] = defaultdict(list)
    for fact in dwd.facts:
        definition = definitions.get(fact.dimensions.currency)
        label = assign_bucket(fact.record.amount, definition) if definition else "unavailable"
        version = definition.version if definition else "unavailable"
        grouped[(fact.dimensions, label, version)].append(fact)
    cells = []
    for (dimensions, label, version), facts in grouped.items():
        aggregate = aggregate_fact_cell(dimensions, tuple(facts))
        cells.append(
            DashboardCell(
                dimensions,
                label,
                version,
                aggregate.success_count,
                aggregate.failed_count,
                aggregate.attempt_amount,
                aggregate.success_amount,
                content_digest("cardbi.dashboard-cell.v1", (dimensions, label, version)),
            )
        )
    ordered_cells = tuple(sorted(cells, key=lambda c: c.cell_id))
    ordered_evidence = tuple(sorted(bundle.evidence, key=lambda e: e.selection.input_version_id))
    ordered_definitions = tuple(sorted(bucket_definitions, key=lambda d: d.currency))
    state = distribution_state(ordered_cells, bucket_definitions)
    members = tuple(
        sorted(
            (
                DatasetMember(
                    link.input_version_id,
                    link.row_version_id,
                    fact.record.canonical_digest,
                    fact.dimensions.business_date,
                    fact.dimensions.institution_id,
                )
                for fact in dwd.facts
                for link in fact.lineage
            ),
            key=lambda m: (m.input_version_id, m.row_version_id),
        )
    )
    # Hash the exact field payload before the validating constructor; no invalid
    # provisional Dataset or all-zero digest bypass is exposed.
    values = dict(
        snapshot_id=snapshot_id,
        scope=scope,
        manifest=bundle.manifest,
        evidence=ordered_evidence,
        members=members,
        cells=ordered_cells,
        bucket_definitions=ordered_definitions,
        amount_distribution_state=state,
        cell_count=len(ordered_cells),
        version=VERSION,
    )
    digest = content_digest(
        VERSION,
        tuple(
            (item.name, values[item.name])
            for item in fields(DashboardDataset)
            if item.name != "dataset_sha256"
        ),
    )
    return DashboardDataset(
        snapshot_id,
        scope,
        bundle.manifest,
        ordered_evidence,
        members,
        ordered_cells,
        ordered_definitions,
        state,
        len(ordered_cells),
        digest,
    )
