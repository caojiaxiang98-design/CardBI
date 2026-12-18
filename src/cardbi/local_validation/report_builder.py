"""Report-only local transforms over authenticated immutable input receipts.

The injected reader authenticates commits, retention and immutable membership.
Structural checks here do not manufacture that authority. No source, DB,
qualification, publication, expiry or repository implementation lives here.
"""

from dataclasses import replace
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Protocol

from cardbi.contracts.report_facts import DwdResult, FixedInputBundle
from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_input import (
    BuildMode,
    DependencyVersion,
    InputSelection,
    ReportInputManifest,
    SafeCode,
    SourceTimeState,
    _canonical,
    _reject,
    _tuple_of,
    _utc,
    _wire,
    canonical_manifest,
    verify_manifest,
)
from cardbi.contracts.report_metrics import ReportRequest
from cardbi.contracts.report_models import CapabilityEvidence
from cardbi.contracts.report_snapshot import BuildIdentity, request_sha256
from cardbi.local_validation.contracts import (
    LOCAL_REPORT_INPUT_VERSION,
    LocalInputReceipt,
    LocalPolicy,
    LocalReportEnvelope,
    LocalReportProvenance,
    LocalReportSpec,
)
from cardbi.metrics.calculations import evaluate_input_quality
from cardbi.metrics.definitions import metric_dependencies
from cardbi.reporting.assembler import assemble_report
from cardbi.reporting.capabilities import evaluate_capabilities
from cardbi.reporting.coverage import evaluate_coverage
from cardbi.reporting.reconciliation import (
    LOCAL_REQUEST_KIND,
    local_generation_dependency,
    local_report_generation_time,
    local_report_identity,
    local_selection_dependencies,
    reconcile_snapshot,
    validate_local_members,
)
from cardbi.reporting.view_models import CHAPTER_LAYOUT
from cardbi.warehouse.dwd import build_dwd
from cardbi.warehouse.dws import CompositeMerchantSelection, aggregate_dws
from cardbi.warehouse.inputs import validate_fixed_inputs


class LocalFixedInputReader(Protocol):
    """Same read_fixed method as LocalInputRepository; no mutation/source methods."""

    def read_fixed(self, receipts: tuple[LocalInputReceipt, ...]) -> FixedInputBundle: ...


def _digest(domain: str, value: object) -> str:
    return sha256(_canonical({"domain": domain, "value": _wire(value)})).hexdigest()


def _receipts(receipts: tuple[LocalInputReceipt, ...]) -> tuple[LocalInputReceipt, ...]:
    _tuple_of(receipts, LocalInputReceipt, nonempty=True)
    for item in receipts:
        item.__post_init__()
        item.reuse_key.__post_init__()
        item.reuse_key.launch_key.__post_init__()
    if (
        len({item.input_version_id for item in receipts}) != len(receipts)
        or len({item.receipt_id for item in receipts}) != len(receipts)
        or len({item.reuse_key.launch_key for item in receipts}) != len(receipts)
    ):
        _reject(SafeCode.DUPLICATE_INPUT)
    return tuple(
        sorted(
            receipts,
            key=lambda item: (
                item.reuse_key.launch_key.business_date,
                item.reuse_key.launch_key.institution_id,
            ),
        )
    )


def _spec(spec: LocalReportSpec) -> None:
    if not isinstance(spec, LocalReportSpec):
        _reject()
    spec.__post_init__()
    spec.filters.__post_init__()
    policy = LocalPolicy()
    if not set(spec.institution_ids) <= set(policy.institution_ids):
        _reject(SafeCode.UNAUTHORIZED)
    if spec.filters.transaction_types:
        _reject(SafeCode.UNKNOWN_DIMENSION)
    if spec.comparison_window is not None and (
        spec.comparison_window.end >= spec.window.start
        or spec.comparison_window.end - spec.comparison_window.start
        != spec.window.end - spec.window.start
    ):
        _reject(SafeCode.INVALID_WINDOW)
    for window in (spec.window, spec.comparison_window):
        if (
            window is not None
            and window.start <= policy.frozen_window.end
            and window.end >= policy.frozen_window.start
        ):
            _reject(SafeCode.INVALID_WINDOW)
    keys = spec.launch_keys
    if len({key.business_date for key in keys}) > policy.max_days or len(keys) > policy.max_units:
        _reject(SafeCode.LIMIT_EXCEEDED)
    if any(
        not key.merchant_id.strip() or key.merchant_id == "unknown" for key in spec.merchant_keys
    ):
        _reject(SafeCode.UNKNOWN_DIMENSION)


def _selection(spec: LocalReportSpec) -> CompositeMerchantSelection | None:
    return (
        CompositeMerchantSelection(
            tuple((key.institution_id, key.merchant_id) for key in spec.merchant_keys)
        )
        if spec.merchant_keys
        else None
    )


def local_report_request_sha256(spec: LocalReportSpec) -> str:
    """Bind the complete local spec without changing ReportFilters' historical bytes."""
    _spec(spec)
    return _digest("cardbi.local-report-request.v1", spec)


def local_report_receipts_sha256(receipts: tuple[LocalInputReceipt, ...]) -> str:
    return _digest("cardbi.local-report-receipts.v1", _receipts(receipts))


def validate_local_report_envelope(envelope: LocalReportEnvelope) -> None:
    """Shared render/codec binding gate; never source or publication authority.

    Receipts reproduce the manifest's immutable selections without reading rows.
    This checks internal consistency, not authenticity of a supplied receipt/hash.
    """
    if not isinstance(envelope, LocalReportEnvelope):
        _reject()
    envelope.__post_init__()
    envelope.model.__post_init__()
    envelope.provenance.__post_init__()
    request_digest = local_report_request_sha256(envelope.request)
    receipts = _receipts(envelope.provenance.receipts)
    dependencies = envelope.model.dependency_versions
    binding = next((item for item in dependencies if item.kind == LOCAL_REQUEST_KIND), None)
    receipts_binding = next(
        (item for item in dependencies if item.kind == "local:report-receipts"), None
    )
    generated = local_report_generation_time(dependencies, envelope.model.cutoff_utc)
    snapshot = _digest(
        "cardbi.local-report-snapshot.v1", (envelope.model.manifest_sha256, envelope.model.request)
    )
    if (
        envelope.mode is not BuildMode.LOCAL_NONFORMAL
        or envelope.contract_version != LOCAL_REPORT_INPUT_VERSION
        or binding is None
        or binding.version != "v1"
        or binding.sha256 != request_digest
        or envelope.model.request.report_id != local_report_identity(request_digest)
        or receipts_binding is None
        or receipts_binding.version != "v1"
        or receipts_binding.sha256 != local_report_receipts_sha256(receipts)
        or snapshot != envelope.snapshot_id
        or envelope.provenance.dependencies != dependencies
        or envelope.provenance.generated_at_utc != generated
        or envelope.provenance.qualification_proven is not False
        or envelope.provenance.source_time_interpretation != LocalPolicy().source_timezone
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    if {item.reuse_key.launch_key for item in receipts} != set(envelope.request.launch_keys):
        _reject(SafeCode.INPUT_MISMATCH)
    inputs = []
    for receipt in receipts:
        if (
            receipt.raw_count != receipt.accepted_count + receipt.duplicate_count
            or receipt.committed_at_utc > envelope.model.cutoff_utc
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        unit = receipt.reuse_key.launch_key
        inputs.append(
            InputSelection(
                BatchIdentity(unit.source, unit.institution_id, unit.business_date),
                receipt.input_version_id,
                receipt.attempt_id,
                receipt.raw_sha256,
                receipt.accepted_content_sha256,
            )
        )
    manifest = ReportInputManifest(
        LOCAL_REPORT_INPUT_VERSION,
        envelope.mode,
        tuple(inputs),
        dependencies,
        envelope.model.cutoff_utc,
        SourceTimeState.TIMEZONE_UNCONFIRMED,
        None,
        None,
        envelope.model.manifest_sha256,
    )
    if receipts != envelope.provenance.receipts or dependencies != manifest.dependencies:
        _reject(SafeCode.INPUT_MISMATCH)
    verify_manifest(manifest)
    selected = {(item.batch_identity, item.input_version_id) for item in inputs}
    if (
        selected
        != {(cell.batch_identity, cell.input_version_id) for cell in envelope.model.coverage.cells}
        or not envelope.model.coverage.current_complete
        or any(
            cell.state.value != "available" or cell.reason_codes
            for cell in envelope.model.coverage.cells
        )
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    expected_selection = local_selection_dependencies(_selection(envelope.request))
    observed_selection = tuple(
        item
        for item in dependencies
        if item.kind == "local:merchant-selection" or item.kind.startswith("local:merchant:")
    )
    if set(expected_selection) != set(observed_selection):
        _reject(SafeCode.INPUT_MISMATCH)


def _validate_options(dwd: DwdResult, spec: LocalReportSpec) -> None:
    dimensions = tuple(fact.dimensions for fact in dwd.facts)
    pairs = {(item.institution_id, item.merchant_id) for item in dimensions}
    if any((key.institution_id, key.merchant_id) not in pairs for key in spec.merchant_keys):
        _reject(SafeCode.UNKNOWN_DIMENSION)
    for name, selected in (
        ("payment_channel_id", spec.filters.payment_channel_ids),
        ("owning_channel_id", spec.filters.owning_channel_ids),
        ("currency", spec.filters.currencies),
        ("card_type", spec.filters.card_types),
        ("three_ds_tag", spec.filters.three_ds_tags),
        ("payment_type_id", spec.filters.payment_type_ids),
    ):
        if not set(selected) <= {getattr(item, name) for item in dimensions}:
            _reject(SafeCode.UNKNOWN_DIMENSION)


def bind_local_report_inputs(
    bundle: FixedInputBundle,
    receipts: tuple[LocalInputReceipt, ...],
    spec: LocalReportSpec,
    *,
    generated_at_utc: datetime,
) -> FixedInputBundle:
    """Verify reader output, then derive a request-bound manifest without altering rows.

    Producer returns the base local manifest. Reserved local report dependencies
    are authored here, not accepted from callers or silently overwritten. Metric
    dependencies may be absent on input; any supplied metric must match runtime.
    """
    _spec(spec)
    _utc(generated_at_utc)
    ordered = _receipts(receipts)
    if not isinstance(bundle, FixedInputBundle):
        _reject()
    bundle.__post_init__()
    manifest = bundle.manifest
    if (
        manifest.mode is not BuildMode.LOCAL_NONFORMAL
        or manifest.contract_version != LOCAL_REPORT_INPUT_VERSION
        or manifest.qualification_id is not None
        or manifest.source_time_state is not SourceTimeState.TIMEZONE_UNCONFIRMED
    ):
        _reject(SafeCode.UNQUALIFIED_INPUT)
    validate_fixed_inputs(bundle)
    expected = {(key.source, key.institution_id, key.business_date) for key in spec.launch_keys}
    observed = {
        (
            item.batch_identity.source_resource_id,
            item.batch_identity.institution_id,
            item.batch_identity.business_date,
        )
        for item in manifest.inputs
    }
    if expected != observed or len(ordered) != len(manifest.inputs):
        _reject(SafeCode.COVERAGE_INCOMPLETE)
    by_input = {item.selection.input_version_id: item for item in bundle.evidence}
    for receipt in ordered:
        evidence = by_input.get(receipt.input_version_id)
        key = receipt.reuse_key.launch_key
        if evidence is None:
            _reject(SafeCode.INPUT_MISMATCH)
        chosen = evidence.selection
        if (
            (key.source, key.institution_id, key.business_date)
            != (
                chosen.batch_identity.source_resource_id,
                chosen.batch_identity.institution_id,
                chosen.batch_identity.business_date,
            )
            or receipt.attempt_id != chosen.run_id
            or receipt.raw_sha256 != chosen.raw_sha256
            or receipt.accepted_content_sha256 != chosen.accepted_content_sha256
            or receipt.member_sha256 != evidence.member_sha256
            or receipt.committed_at_utc != evidence.committed_at_utc
            or (receipt.raw_count, receipt.accepted_count, receipt.duplicate_count)
            != (evidence.raw_count, evidence.accepted_count, evidence.duplicate_count)
        ):
            _reject(SafeCode.INPUT_MISMATCH)
        if not evidence.complete or evidence.conflict_count or evidence.quarantined_count:
            _reject(SafeCode.COVERAGE_INCOMPLETE)
    versions = {item.kind: item for item in metric_dependencies()}
    for dependency in manifest.dependencies:
        if dependency.kind.startswith("metric:") and versions.get(dependency.kind) != dependency:
            _reject(SafeCode.INPUT_MISMATCH)
        if dependency.kind.startswith(("local:report-", "local:merchant")):
            _reject(SafeCode.DUPLICATE_DEPENDENCY)
    versions.update((item.kind, item) for item in manifest.dependencies)
    versions.update((item.kind, item) for item in local_selection_dependencies(_selection(spec)))
    additions = (
        DependencyVersion(LOCAL_REQUEST_KIND, "v1", local_report_request_sha256(spec)),
        local_generation_dependency(generated_at_utc),
        DependencyVersion("local:report-receipts", "v1", local_report_receipts_sha256(ordered)),
        DependencyVersion("local:report-base-manifest", "v1", manifest.manifest_sha256),
        DependencyVersion(
            "local:report-builder",
            "v1",
            _digest(
                "cardbi.local-report-builder.v1",
                ("shared-dwd-v1", "shared-dws-v1", "shared-ads-v1", "local-evidence-v1"),
            ),
        ),
    )
    versions.update((item.kind, item) for item in additions)
    bound = replace(manifest, dependencies=tuple(versions.values()))
    bound = replace(bound, manifest_sha256=sha256(canonical_manifest(bound)).hexdigest())
    local_report_generation_time(bound.dependencies, bound.cutoff_utc)
    return replace(bundle, manifest=bound)


class LocalReportBuilder:
    def __init__(
        self, inputs: LocalFixedInputReader, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self._inputs = inputs
        self._clock = clock if clock is not None else _utc_now

    def build(
        self,
        receipts: tuple[LocalInputReceipt, ...],
        spec: LocalReportSpec,
        *,
        generated_at_utc: datetime | None = None,
    ) -> LocalReportEnvelope:
        _spec(spec)
        ordered = _receipts(receipts)
        generated = self._clock() if generated_at_utc is None else generated_at_utc
        _utc(generated)
        bundle = bind_local_report_inputs(
            self._inputs.read_fixed(ordered), ordered, spec, generated_at_utc=generated
        )
        manifest = bundle.manifest
        request = ReportRequest(
            local_report_identity(local_report_request_sha256(spec)),
            spec.window,
            spec.comparison_window,
            spec.filters,
        )
        snapshot_id = _digest(
            "cardbi.local-report-snapshot.v1", (manifest.manifest_sha256, request)
        )
        identity = BuildIdentity(
            snapshot_id, request.report_id, manifest.manifest_sha256, request_sha256(request), 1
        )
        coverage = evaluate_coverage(bundle, request)
        if not coverage.current_complete or any(
            cell.state.value != "available" for cell in coverage.cells
        ):
            _reject(SafeCode.COVERAGE_INCOMPLETE)
        dwd = build_dwd(bundle)
        validate_local_members(bundle, dwd)
        _validate_options(dwd, spec)
        dws = aggregate_dws(dwd, request, merchant_selection=_selection(spec))
        evidence = CapabilityEvidence(
            manifest.inputs, manifest.source_time_state, None, (), (), (), (), None
        )
        planned = {name for _, _, modules in CHAPTER_LAYOUT for name in modules}
        capabilities = tuple(
            item
            for item in evaluate_capabilities(coverage, evidence, mode=BuildMode.LOCAL_NONFORMAL)
            if item.module_id in planned
        )
        model = assemble_report(
            identity,
            manifest.cutoff_utc,
            request,
            dws,
            evaluate_input_quality(bundle),
            coverage,
            capabilities,
            manifest.dependencies,
        )
        reconcile_snapshot(bundle, dwd, dws, model)
        return LocalReportEnvelope(
            BuildMode.LOCAL_NONFORMAL,
            snapshot_id,
            spec,
            model,
            LocalReportProvenance(ordered, manifest.dependencies, generated),
        )


def _utc_now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "LocalFixedInputReader",
    "LocalReportBuilder",
    "bind_local_report_inputs",
    "local_report_request_sha256",
    "local_report_receipts_sha256",
    "validate_local_report_envelope",
]
