"""Ordered fixed-input to immutable-snapshot build orchestration."""

from cardbi.contracts.report_input import (
    BuildMode,
    ReportInputManifest,
    SafeCode,
    SnapshotContractError,
)
from cardbi.contracts.report_metrics import ReportRequest
from cardbi.contracts.report_models import CapabilityEvidence
from cardbi.contracts.report_ports import (
    FixedInputReader,
    QualificationReader,
    SnapshotBuildRepository,
)
from cardbi.contracts.report_snapshot import BuildEvidence, BuildStage, BuildState, FrozenSnapshot
from cardbi.metrics.calculations import evaluate_input_quality
from cardbi.reporting.assembler import assemble_report
from cardbi.reporting.capabilities import evaluate_capabilities
from cardbi.reporting.coverage import evaluate_coverage
from cardbi.reporting.qualification import require_qualified_manifest
from cardbi.reporting.reconciliation import reconcile_snapshot
from cardbi.reporting.snapshot_service import SnapshotLifecycleService
from cardbi.reporting.view_models import CHAPTER_LAYOUT
from cardbi.warehouse.dwd import build_dwd
from cardbi.warehouse.dws import aggregate_dws


class TrustedReportBuilder:
    """Pure transforms outside DB transactions; each repository call is atomic."""

    def __init__(
        self,
        reader: FixedInputReader,
        qualifications: QualificationReader,
        builds: SnapshotBuildRepository,
        *,
        allow_synthetic: bool = False,
    ) -> None:
        self._reader = reader
        self._qualifications = qualifications
        self._builds = builds
        self._lifecycle = SnapshotLifecycleService(builds)
        self._allow_synthetic = allow_synthetic

    def build(self, manifest: ReportInputManifest, request: ReportRequest) -> FrozenSnapshot:
        if not isinstance(manifest, ReportInputManifest) or not isinstance(request, ReportRequest):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        manifest.__post_init__()
        request.__post_init__()
        permitted_modes = (
            {BuildMode.QUALIFIED, BuildMode.SYNTHETIC}
            if self._allow_synthetic
            else {BuildMode.QUALIFIED}
        )
        if manifest.mode not in permitted_modes:
            raise SnapshotContractError(SafeCode.UNQUALIFIED_INPUT)
        if manifest.mode is BuildMode.QUALIFIED:
            qualification = self._qualifications.get(manifest.qualification_id or "")
            require_qualified_manifest(manifest, qualification)

        evidence = self._lifecycle.begin(manifest, request)
        identity = evidence.identity
        bundle = self._reader.read(manifest)
        dwd = build_dwd(bundle)
        if BuildStage.DWD not in evidence.completed_stages:
            self._builds.store_dwd(identity, dwd)
            evidence = self._confirmed(identity.snapshot_id, BuildStage.DWD, dwd.facts_sha256)
        else:
            self._match(evidence, BuildStage.DWD, dwd.facts_sha256)

        dws = aggregate_dws(dwd, request)
        if BuildStage.DWS not in evidence.completed_stages:
            self._builds.store_dws(identity, dws)
            evidence = self._confirmed(identity.snapshot_id, BuildStage.DWS, dws.dws_sha256)
        else:
            self._match(evidence, BuildStage.DWS, dws.dws_sha256)

        coverage = evaluate_coverage(bundle, request)
        capability_evidence = CapabilityEvidence(
            source_inputs=manifest.inputs,
            source_time_state=manifest.source_time_state,
            confirmed_source_timezone=manifest.confirmed_source_timezone,
            mapping_versions=tuple(
                item for item in manifest.dependencies if item.kind.startswith("mapping:")
            ),
            event_inputs=(),
            bucket_approval_sha256s=(),
            rule_approval_sha256s=(),
            qualification_id=manifest.qualification_id,
        )
        planned_modules = {module_id for _, _, modules in CHAPTER_LAYOUT for module_id in modules}
        capabilities = tuple(
            item
            for item in evaluate_capabilities(coverage, capability_evidence)
            if item.module_id in planned_modules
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
        proof = reconcile_snapshot(bundle, dwd, dws, model)
        if BuildStage.ADS not in evidence.completed_stages:
            self._builds.store_ads(identity, model)
            evidence = self._confirmed(identity.snapshot_id, BuildStage.ADS, proof.layer_digests[2])
        else:
            self._match(evidence, BuildStage.ADS, proof.layer_digests[2])
        if evidence.state is BuildState.BUILDING:
            evidence = self._lifecycle.validate(identity, proof)
        if evidence.state not in (BuildState.VALIDATED, BuildState.FROZEN):
            raise SnapshotContractError(SafeCode.VALIDATION_FAILED)
        return self._lifecycle.freeze(identity, proof)

    def _confirmed(self, snapshot_id: str, stage: BuildStage, digest: str) -> BuildEvidence:
        evidence = self._builds.inspect_build(snapshot_id)
        if evidence is None:
            raise SnapshotContractError(SafeCode.COMMIT_UNKNOWN)
        self._match(evidence, stage, digest)
        return evidence

    @staticmethod
    def _match(evidence: object, stage: BuildStage, digest: str) -> None:
        if not isinstance(evidence, BuildEvidence):
            raise SnapshotContractError(SafeCode.INVALID_CONTRACT)
        try:
            index = evidence.completed_stages.index(stage)
        except ValueError:
            raise SnapshotContractError(SafeCode.MISSING_EVIDENCE) from None
        if evidence.stage_digests[index] != digest:
            raise SnapshotContractError(SafeCode.DIGEST_MISMATCH)


__all__ = ["TrustedReportBuilder"]
