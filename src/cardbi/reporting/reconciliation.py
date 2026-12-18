"""Cross-layer reconciliation without a second metric implementation."""

import hashlib
from datetime import datetime

from cardbi.contracts.report_facts import DwdResult, FixedInputBundle
from cardbi.contracts.report_input import (
    BuildMode,
    DependencyVersion,
    ReportInputManifest,
    SafeCode,
    SnapshotContractError,
    _canonical,
    _digest,
    _utc,
    _wire,
)
from cardbi.contracts.report_metrics import DwsResult
from cardbi.contracts.report_models import CapabilityEvidence, ReportViewModel
from cardbi.contracts.report_snapshot import BuildIdentity, ValidationProof, request_sha256
from cardbi.metrics.calculations import evaluate_input_quality
from cardbi.reporting.assembler import assemble_report
from cardbi.reporting.capabilities import evaluate_capabilities
from cardbi.reporting.coverage import evaluate_coverage
from cardbi.reporting.view_models import CHAPTER_LAYOUT
from cardbi.warehouse.dwd import build_dwd
from cardbi.warehouse.dws import (
    CompositeMerchantSelection,
    aggregate_dws,
    merchant_pair_sha256,
)

LOCAL_REQUEST_KIND = "local:report-request"
LOCAL_SELECTION_KIND = "local:merchant-selection"
LOCAL_PAIR_PREFIX = "local:merchant:"
LOCAL_GENERATION_KIND = "local:report-generation"


def local_generation_dependency(generated_at_utc: datetime) -> DependencyVersion:
    """Bind an actual UTC build-start, retaining its canonical value for replay.

    The timestamp is a dependency version, not the input cutoff. Existing model
    fields and historical canonical domains do not change.
    """
    _utc(generated_at_utc)
    digest = hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.local-report-generation.v1",
                "generated_at_utc": _wire(generated_at_utc),
            }
        )
    ).hexdigest()
    return DependencyVersion(LOCAL_GENERATION_KIND, f"v1:{_wire(generated_at_utc)}", digest)


def local_report_generation_time(
    dependencies: tuple[DependencyVersion, ...],
    cutoff_utc: datetime,
) -> datetime:
    """Check generation value/hash and ordering independently of snapshot IDs."""
    generation = tuple(item for item in dependencies if item.kind == LOCAL_GENERATION_KIND)
    if len(generation) != 1:
        raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
    dependency = generation[0]
    try:
        generated = datetime.fromisoformat(dependency.version.removeprefix("v1:"))
    except ValueError:
        raise SnapshotContractError(SafeCode.INVALID_TIME) from None
    _utc(generated)
    _utc(cutoff_utc)
    if generated < cutoff_utc:
        raise SnapshotContractError(SafeCode.INVALID_TIME)
    if local_generation_dependency(generated) != dependency:
        raise SnapshotContractError(SafeCode.DIGEST_MISMATCH)
    return generated


def local_report_identity(spec_sha256: str) -> str:
    """Stable local report series for CAS; inputs/generation bind the snapshot."""
    _digest(spec_sha256)
    return hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.local-report.v1",
                "mode": BuildMode.LOCAL_NONFORMAL.value,
                "request_sha256": spec_sha256,
            }
        )
    ).hexdigest()


def local_selection_dependencies(
    selection: CompositeMerchantSelection | None,
) -> tuple[DependencyVersion, ...]:
    """Bind all/selected distinctly; pair hashes let reconciliation replay selection.

    Full opaque pairs remain in the local envelope request. Digests allow the
    unchanged reconciliation API to select matching DWD pairs, including a valid
    empty result when a requested pair has no facts. No metric formula is added.
    """
    if selection is not None:
        selection.__post_init__()
    hashes = (
        tuple(sorted(merchant_pair_sha256(*pair) for pair in selection.keys)) if selection else ()
    )
    marker = hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.local-merchant-selection.v1",
                "selected": hashes if selection is not None else None,
            }
        )
    ).hexdigest()
    return (
        DependencyVersion(
            LOCAL_SELECTION_KIND, "v1" if selection is not None else "all-v1", marker
        ),
        *(DependencyVersion(LOCAL_PAIR_PREFIX + value, "v1", value) for value in hashes),
    )


def _local_selection(
    manifest: ReportInputManifest, dwd: DwdResult
) -> CompositeMerchantSelection | None:
    by_kind = {item.kind: item for item in manifest.dependencies}
    marker = by_kind.get(LOCAL_SELECTION_KIND)
    if marker is None:
        raise SnapshotContractError(SafeCode.MISSING_EVIDENCE)
    members = tuple(
        item for item in manifest.dependencies if item.kind.startswith(LOCAL_PAIR_PREFIX)
    )
    hashes = {item.sha256 for item in members}
    if any(
        item.kind != LOCAL_PAIR_PREFIX + item.sha256 or item.version != "v1" for item in members
    ):
        raise SnapshotContractError(SafeCode.INPUT_MISMATCH)
    if marker.version == "all-v1":
        if members or marker != local_selection_dependencies(None)[0]:
            raise SnapshotContractError(SafeCode.INPUT_MISMATCH)
        return None
    expected = hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.local-merchant-selection.v1",
                "selected": tuple(sorted(hashes)),
            }
        )
    ).hexdigest()
    if marker.version != "v1" or marker.sha256 != expected:
        raise SnapshotContractError(SafeCode.DIGEST_MISMATCH)
    return CompositeMerchantSelection(
        tuple(
            {
                (fact.dimensions.institution_id, fact.dimensions.merchant_id)
                for fact in dwd.facts
                if fact.dimensions.merchant_id.strip()
                and fact.dimensions.merchant_id != "unknown"
                and merchant_pair_sha256(
                    fact.dimensions.institution_id, fact.dimensions.merchant_id
                )
                in hashes
            }
        )
    )


def _reconcile_local(
    bundle: FixedInputBundle,
    dwd: DwdResult,
    dws: DwsResult,
    model: ReportViewModel,
) -> None:
    local_report_generation_time(bundle.manifest.dependencies, bundle.manifest.cutoff_utc)
    request_binding = next(
        (item for item in bundle.manifest.dependencies if item.kind == LOCAL_REQUEST_KIND), None
    )
    snapshot_id = hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.local-report-snapshot.v1",
                "value": _wire((bundle.manifest.manifest_sha256, model.request)),
            }
        )
    ).hexdigest()
    if (
        request_binding is None
        or request_binding.version != "v1"
        or local_report_identity(request_binding.sha256) != model.request.report_id
        or model.snapshot_id != snapshot_id
        or build_dwd(bundle) != dwd
    ):
        raise SnapshotContractError(SafeCode.RECONCILIATION_FAILED)
    validate_local_members(bundle, dwd)
    expected = aggregate_dws(
        dwd, model.request, merchant_selection=_local_selection(bundle.manifest, dwd)
    )
    if expected != dws:
        raise SnapshotContractError(SafeCode.RECONCILIATION_FAILED)
    evidence = CapabilityEvidence(
        bundle.manifest.inputs,
        bundle.manifest.source_time_state,
        bundle.manifest.confirmed_source_timezone,
        (),
        (),
        (),
        (),
        None,
    )
    planned = {name for _, _, modules in CHAPTER_LAYOUT for name in modules}
    capabilities = tuple(
        item
        for item in evaluate_capabilities(model.coverage, evidence, mode=BuildMode.LOCAL_NONFORMAL)
        if item.module_id in planned
    )
    identity = BuildIdentity(
        model.snapshot_id,
        model.request.report_id,
        model.manifest_sha256,
        request_sha256(model.request),
        1,
    )
    rebuilt = assemble_report(
        identity,
        bundle.manifest.cutoff_utc,
        model.request,
        expected,
        evaluate_input_quality(bundle),
        evaluate_coverage(bundle, model.request),
        capabilities,
        bundle.manifest.dependencies,
    )
    if rebuilt != model:
        raise SnapshotContractError(SafeCode.RECONCILIATION_FAILED)


def validate_local_members(bundle: FixedInputBundle, dwd: DwdResult) -> None:
    """Whole-day local receipts cannot admit another unit's rows/provenance."""
    units = {item.input_version_id: item for item in bundle.manifest.inputs}
    for fact in dwd.facts:
        for link in fact.lineage:
            selected = units[link.input_version_id]
            if (
                fact.dimensions.business_date != selected.batch_identity.business_date
                or fact.record.first_observed_run_id != selected.run_id
                or fact.record.raw_sha256 != selected.raw_sha256
            ):
                raise SnapshotContractError(SafeCode.INPUT_MISMATCH)


def reconcile_snapshot(
    bundle: FixedInputBundle, dwd: DwdResult, dws: DwsResult, model: ReportViewModel
) -> ValidationProof:
    bundle.__post_init__()
    dwd.__post_init__()
    dws.__post_init__()
    model.__post_init__()
    if (
        bundle.manifest.manifest_sha256 != model.manifest_sha256
        or bundle.manifest.cutoff_utc != model.cutoff_utc
        or bundle.manifest.dependencies != model.dependency_versions
        or dwd.member_count != len(bundle.rows)
        or dwd.unique_fact_count != len(dwd.facts)
        or sum(len(fact.lineage) for fact in dwd.facts) != len(bundle.rows)
    ):
        raise SnapshotContractError(SafeCode.RECONCILIATION_FAILED)
    if bundle.manifest.mode is BuildMode.LOCAL_NONFORMAL:
        _reconcile_local(bundle, dwd, dws, model)
    else:
        expected_dws = aggregate_dws(dwd, model.request)
        if expected_dws != dws:
            raise SnapshotContractError(SafeCode.RECONCILIATION_FAILED)
    if evaluate_coverage(bundle, model.request) != model.coverage:
        raise SnapshotContractError(SafeCode.RECONCILIATION_FAILED)
    ads_sha256 = hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.report-content.v1",
                "model": _wire(model),
            }
        )
    ).hexdigest()
    payload = {
        "snapshot_id": model.snapshot_id,
        "manifest_sha256": model.manifest_sha256,
        "member_count": len(bundle.rows),
        "unique_fact_count": dwd.unique_fact_count,
        "dwd_sha256": dwd.facts_sha256,
        "dws_sha256": dws.dws_sha256,
        "ads_sha256": ads_sha256,
    }
    reconciliation = hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.report-reconciliation.v1",
                "evidence": payload,
            }
        )
    ).hexdigest()
    return ValidationProof(
        snapshot_id=model.snapshot_id,
        manifest_sha256=model.manifest_sha256,
        layer_digests=(dwd.facts_sha256, dws.dws_sha256, ads_sha256),
        reconciliation_sha256=reconciliation,
        passed=True,
    )


__all__ = ["reconcile_snapshot"]
