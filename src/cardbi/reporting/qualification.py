"""Match a manifest against the reviewed receipt returned by QualificationReader."""

from cardbi.contracts.report_input import (
    BuildMode,
    ReportInputManifest,
    SnapshotContractError,
    verify_manifest,
)
from cardbi.contracts.report_snapshot import QualificationRecord

# The approved primary transaction view, not an extensible source-support registry.
PRIMARY_TRANSACTION_SOURCE = "Iff80808101836a1f6a1fe2e5018383a6702c4dc0"


class InputNotQualifiedError(ValueError):
    """Task 4's fixed application error; contains no supplied receipt or input data."""

    code = "report.input_not_qualified"

    def __init__(self) -> None:
        super().__init__(self.code)


def require_qualified_manifest(
    manifest: ReportInputManifest,
    qualification: QualificationRecord | None,
) -> None:
    """Refuse synthetic mode and mismatched/missing reviewed eligible-input receipts.

    The frozen QualificationReader port must authenticate the retained campaign,
    READY and handoff digests and return None for missing, unreviewed or stale
    evidence. This function checks that reader's receipt against the exact selected
    scope, including run, RAW/content digests and source-time confirmation. A DTO's
    construction, ingestion success or qualification ID alone is never approval.
    No wall-clock expiry, latest lookup or campaign-wide expansion is inferred.
    """
    valid = False
    try:
        verify_manifest(manifest)
        if isinstance(qualification, QualificationRecord):
            qualification.__post_init__()
            for item in (*manifest.inputs, *qualification.eligible_inputs):
                item.__post_init__()
            valid = (
                manifest.mode is BuildMode.QUALIFIED
                and manifest.qualification_id == qualification.qualification_id
                and manifest.source_time_state is qualification.source_time_state
                and manifest.confirmed_source_timezone == qualification.confirmed_source_timezone
                and all(
                    item.batch_identity.source_resource_id == PRIMARY_TRANSACTION_SOURCE
                    and item in qualification.eligible_inputs
                    for item in manifest.inputs
                )
            )
    except SnapshotContractError:
        valid = False
    # Raise outside the handler: rejected evidence never remains in an exception chain.
    if not valid:
        raise InputNotQualifiedError() from None
