"""Pure dataset integrity, never source or publication authority.

A later writer must independently reattest live authenticated local receipts,
retention, immutable membership and fencing. A matching digest grants no authority.
"""

from dataclasses import dataclass, field, fields
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256

from cardbi.contracts.report_facts import FactDimensions, InputEvidence
from cardbi.contracts.report_input import (
    BuildMode,
    CapabilityState,
    DependencyVersion,
    InputSelection,
    ReportInputManifest,
    SafeCode,
    _Contract,
    _canonical,
    _count,
    _digest,
    _input_key,
    _reject,
    _text,
    _tuple_of,
    _wire,
    verify_manifest,
)
from cardbi.contracts.report_metrics import BucketDefinition, DwsCell
from cardbi.local_validation.dashboard.contracts import DashboardScope
from cardbi.metrics.buckets import bucket_dependency
from cardbi.metrics.definitions import metric_dependencies

VERSION = "cardbi.dashboard-dataset.v1"


def content_digest(domain: str, value: object) -> str:
    return sha256(_canonical({"domain": domain, "value": _wire(value)})).hexdigest()


def scope_units(scope: DashboardScope) -> set[tuple[date, str]]:
    if not isinstance(scope, DashboardScope):
        _reject()
    _tuple_of(scope.institution_ids, str)
    if scope.institution_ids != tuple(sorted(set(scope.institution_ids))):
        _reject(SafeCode.INPUT_MISMATCH)
    scope.__post_init__()
    return {
        (window.start + timedelta(days=offset), institution)
        for window in (scope.window, scope.comparison_window)
        if window is not None
        for offset in range((window.end - window.start).days + 1)
        for institution in scope.institution_ids
    }


@dataclass(frozen=True, slots=True, repr=False)
class DatasetMember(_Contract):
    """Exact safe immutable membership; no source record or card group retained."""

    input_version_id: str
    row_version_id: str
    canonical_digest: str
    business_date: date
    institution_id: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        for value in (self.input_version_id, self.row_version_id, self.canonical_digest):
            _digest(value)
        if type(self.business_date) is not date:
            _reject()
        _text(self.institution_id, 128)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardCell(_Contract):
    dimensions: FactDimensions
    bucket_label: str
    bucket_version: str
    success_count: int
    failed_count: int
    attempt_amount: Decimal
    success_amount: Decimal
    cell_id: str

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        if not isinstance(self.dimensions, FactDimensions):
            _reject()
        self.dimensions.__post_init__()
        DwsCell(
            self.dimensions,
            self.success_count,
            self.failed_count,
            self.attempt_amount,
            self.success_amount,
        )
        _text(self.bucket_label)
        _text(self.bucket_version, 64)
        _digest(self.cell_id)
        if (
            self.attempt_amount < 0
            or self.success_amount < 0
            or self.success_amount > self.attempt_amount
        ):
            _reject(SafeCode.INVALID_MONEY)
        if self.cell_id != content_digest(
            "cardbi.dashboard-cell.v1",
            (
                self.dimensions,
                self.bucket_label,
                self.bucket_version,
            ),
        ):
            _reject(SafeCode.DIGEST_MISMATCH)


def distribution_state(
    cells: tuple[DashboardCell, ...],
    definitions: tuple[BucketDefinition, ...],
) -> CapabilityState:
    if not definitions:
        return CapabilityState.UNAVAILABLE
    return (
        CapabilityState.DEGRADED
        if any(c.bucket_label == "unavailable" for c in cells)
        else CapabilityState.AVAILABLE
    )


def dataset_digest(dataset: DashboardDataset) -> str:
    payload = tuple(
        (item.name, getattr(dataset, item.name))
        for item in fields(dataset)
        if item.name != "dataset_sha256"
    )
    return content_digest(VERSION, payload)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardDataset(_Contract):
    snapshot_id: str
    scope: DashboardScope
    manifest: ReportInputManifest
    evidence: tuple[InputEvidence, ...]
    members: tuple[DatasetMember, ...]
    cells: tuple[DashboardCell, ...]
    bucket_definitions: tuple[BucketDefinition, ...]
    amount_distribution_state: CapabilityState
    cell_count: int
    dataset_sha256: str
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _Contract.__post_init__(self)
        _digest(self.snapshot_id)
        _digest(self.dataset_sha256)
        if self.version != VERSION:
            _reject()
        # Inspect the stored bytes/order before shared validators, which normalize
        # frozen manifests/scopes in place. Revalidation must never repair mutation.
        if not isinstance(self.manifest, ReportInputManifest):
            _reject()
        _tuple_of(self.manifest.inputs, InputSelection)
        _tuple_of(self.manifest.dependencies, DependencyVersion)
        if self.manifest.inputs != tuple(
            sorted(self.manifest.inputs, key=_input_key)
        ) or self.manifest.dependencies != tuple(
            sorted(self.manifest.dependencies, key=lambda d: d.kind)
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        if self.dataset_sha256 != dataset_digest(self):
            _reject(SafeCode.DIGEST_MISMATCH)
        units = scope_units(self.scope)
        verify_manifest(self.manifest)
        if self.manifest.mode is not BuildMode.LOCAL_NONFORMAL:
            _reject(SafeCode.UNQUALIFIED_INPUT)
        selections = {s.input_version_id: s for s in self.manifest.inputs}
        if {
            (s.batch_identity.business_date, s.batch_identity.institution_id)
            for s in selections.values()
        } != units or len(selections) != len(units):
            _reject(SafeCode.COVERAGE_INCOMPLETE)
        for selection in selections.values():
            selection.__post_init__()
            if selection.batch_identity.source_resource_id != "card_order2.v1":
                _reject(SafeCode.INPUT_MISMATCH)
        _tuple_of(self.evidence, InputEvidence)
        _tuple_of(self.members, DatasetMember)
        _tuple_of(self.cells, DashboardCell)
        _tuple_of(self.bucket_definitions, BucketDefinition)
        if len(self.evidence) != len(selections) or {e.selection for e in self.evidence} != set(
            selections.values()
        ):
            _reject(SafeCode.DUPLICATE_INPUT)
        member_keys: set[tuple[str, str]] = set()
        member_population: dict[tuple[date, str], set[str]] = {unit: set() for unit in units}
        # This index lives only for this validation call. Keep empty receipts and
        # every original member object; hashes/order/individual checks are unchanged.
        members_by_input: dict[str, list[DatasetMember]] = {identity: [] for identity in selections}
        for member in self.members:
            member.__post_init__()
            key = (member.input_version_id, member.row_version_id)
            selected = selections.get(member.input_version_id)
            if key in member_keys or selected is None:
                _reject(SafeCode.MEMBER_MISMATCH)
            member_keys.add(key)
            if (member.business_date, member.institution_id) != (
                selected.batch_identity.business_date,
                selected.batch_identity.institution_id,
            ):
                _reject(SafeCode.INPUT_MISMATCH)
            member_population[(member.business_date, member.institution_id)].add(
                member.row_version_id
            )
            members_by_input[member.input_version_id].append(member)
        for evidence in self.evidence:
            evidence.__post_init__()
            if (
                not evidence.complete
                or evidence.conflict_count
                or evidence.quarantined_count
                or evidence.committed_at_utc > self.manifest.cutoff_utc
            ):
                _reject(SafeCode.COVERAGE_INCOMPLETE)
            members = members_by_input[evidence.selection.input_version_id]
            member_hash = sha256(
                _canonical(
                    {
                        "domain": "cardbi.report-members.v1",
                        "input_version_id": evidence.selection.input_version_id,
                        "row_version_ids": sorted(m.row_version_id for m in members),
                    }
                )
            ).hexdigest()
            accepted_hash = sha256(
                _canonical(sorted(m.canonical_digest for m in members))
            ).hexdigest()
            if (
                len(members) != evidence.accepted_count
                or member_hash != evidence.member_sha256
                or accepted_hash != evidence.selection.accepted_content_sha256
            ):
                _reject(SafeCode.MEMBER_MISMATCH)
        dependencies = {d.kind: d for d in self.manifest.dependencies}
        for dependency in metric_dependencies():
            if dependencies.get(dependency.kind) != dependency:
                _reject(SafeCode.INPUT_MISMATCH)
        definitions = {d.currency: d for d in self.bucket_definitions}
        if len(definitions) != len(self.bucket_definitions):
            _reject(SafeCode.DUPLICATE_DEPENDENCY)
        from cardbi.metrics.buckets import assign_bucket

        approved_bucket_labels: dict[str, set[str]] = {}
        for definition in self.bucket_definitions:
            dependency = bucket_dependency(definition)
            if dependencies.get(dependency.kind) != dependency:
                _reject(SafeCode.BUCKET_UNAPPROVED)
            # Derive only within this validation call, after the unchanged receipt
            # checks. Each cell still checks its own version and label below.
            approved_bucket_labels[definition.currency] = {
                assign_bucket(edge, definition) for edge in definition.edges
            }
        ids: set[str] = set()
        cell_population = dict.fromkeys(units, 0)
        for cell in self.cells:
            cell.__post_init__()
            if cell.cell_id in ids:
                _reject(SafeCode.DUPLICATE_INPUT)
            ids.add(cell.cell_id)
            if (cell.dimensions.business_date, cell.dimensions.institution_id) not in units:
                _reject(SafeCode.INPUT_MISMATCH)
            # aggregate_fact_cell counts every retained source kind; consumption
            # filtering belongs only to terminal metric evaluation, not this gate.
            cell_population[(cell.dimensions.business_date, cell.dimensions.institution_id)] += (
                cell.success_count + cell.failed_count
            )
            cell_definition = definitions.get(cell.dimensions.currency)
            if cell_definition is None:
                if (cell.bucket_label, cell.bucket_version) != ("unavailable", "unavailable"):
                    _reject(SafeCode.BUCKET_UNAPPROVED)
            else:
                if (
                    cell.bucket_version != cell_definition.version
                    or cell.bucket_label not in approved_bucket_labels[cell.dimensions.currency]
                ):
                    _reject(SafeCode.BUCKET_UNAPPROVED)
        if any(cell_population[unit] != len(member_population[unit]) for unit in units):
            _reject(SafeCode.RECONCILIATION_FAILED)
        _count(self.cell_count)
        if self.cell_count != len(
            self.cells
        ) or self.amount_distribution_state is not distribution_state(
            self.cells, self.bucket_definitions
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        # Require canonical stored order, so revalidation never silently repairs tampering.
        if (
            self.evidence
            != tuple(sorted(self.evidence, key=lambda e: e.selection.input_version_id))
            or self.members
            != tuple(sorted(self.members, key=lambda m: (m.input_version_id, m.row_version_id)))
            or self.cells != tuple(sorted(self.cells, key=lambda c: c.cell_id))
            or self.bucket_definitions
            != tuple(sorted(self.bucket_definitions, key=lambda d: d.currency))
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        if self.dataset_sha256 != dataset_digest(self):
            _reject(SafeCode.DIGEST_MISMATCH)

    def revalidate(self) -> None:
        self.__post_init__()
