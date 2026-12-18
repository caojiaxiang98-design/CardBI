"""Reviewed-reader receipt matching; synthetic examples grant no real READY evidence."""

from dataclasses import replace
from hashlib import sha256

import pytest

from cardbi.contracts.report_input import BuildMode, SourceTimeState, canonical_manifest
from cardbi.contracts.report_snapshot import QualificationRecord
from cardbi.reporting.coverage import evaluate_coverage
from cardbi.reporting.qualification import InputNotQualifiedError, require_qualified_manifest
from tests.helpers.report_snapshots import digest
from tests.unit.reporting.test_coverage import PRIMARY_SOURCE, report_request, synthetic_bundle


def qualification_fixture():
    fixed = synthetic_bundle(((1, "000109"),), source=PRIMARY_SOURCE)
    provisional = replace(fixed.manifest, mode=BuildMode.QUALIFIED, qualification_id="synthetic-q")
    selected = replace(
        provisional, manifest_sha256=sha256(canonical_manifest(provisional)).hexdigest()
    )
    receipt = QualificationRecord(
        "synthetic-q",
        "synthetic-campaign",
        digest("campaign-manifest"),
        digest("reviewed-ready"),
        digest("reviewed-handoff"),
        selected.inputs,
        SourceTimeState.TIMEZONE_UNCONFIRMED,
        None,
    )
    return selected, receipt, fixed


def test_exact_reviewed_reader_receipt_accepts_only_eligible_subset() -> None:
    selected, receipt, _ = qualification_fixture()
    assert require_qualified_manifest(selected, receipt) is None
    other = synthetic_bundle(((2, "000109"),), source=PRIMARY_SOURCE).manifest.inputs[0]
    larger_receipt = replace(receipt, eligible_inputs=receipt.eligible_inputs + (other,))
    assert require_qualified_manifest(selected, larger_receipt) is None


def test_stopped_campaign_subset_does_not_become_full_scope() -> None:
    selected, receipt, fixed = qualification_fixture()
    require_qualified_manifest(selected, receipt)
    result = evaluate_coverage(replace(fixed, manifest=selected), report_request())
    assert result.cells[0].state.value == "available"
    assert result.cells[1].input_version_id is None
    assert not result.current_complete


def test_qualified_zero_still_needs_complete_requested_scope() -> None:
    selected, receipt, fixed = qualification_fixture()
    require_qualified_manifest(selected, receipt)
    result = evaluate_coverage(replace(fixed, manifest=selected), report_request(end=1))
    assert result.current_complete
    assert fixed.rows == ()
    assert result.cells[0].input_version_id == selected.inputs[0].input_version_id


def test_unreviewed_handoff_cannot_qualify() -> None:
    selected, _, _ = qualification_fixture()
    # A missing/unreviewed/stale READY or handoff is returned as None by the frozen reader port.
    with pytest.raises(InputNotQualifiedError, match="^report.input_not_qualified$"):
        require_qualified_manifest(selected, None)


@pytest.mark.parametrize(
    "field",
    (
        "qualification_id",
        "source_time_state",
        "eligible_inputs",
    ),
)
def test_mismatched_receipt_cannot_qualify(field: str) -> None:
    selected, receipt, _ = qualification_fixture()
    if field == "qualification_id":
        receipt = replace(receipt, qualification_id="synthetic-stale-q")
    elif field == "source_time_state":
        receipt = replace(
            receipt, source_time_state=SourceTimeState.CONFIRMED, confirmed_source_timezone="UTC"
        )
    else:
        receipt = replace(
            receipt,
            eligible_inputs=synthetic_bundle(
                ((2, "000109"),),
                source=PRIMARY_SOURCE,
            ).manifest.inputs,
        )
    with pytest.raises(InputNotQualifiedError):
        require_qualified_manifest(selected, receipt)


@pytest.mark.parametrize(
    "field",
    (
        "run_id",
        "input_version_id",
        "raw_sha256",
        "accepted_content_sha256",
        "batch_identity",
    ),
)
def test_every_input_tuple_field_must_match(field: str) -> None:
    selected, receipt, _ = qualification_fixture()
    item = receipt.eligible_inputs[0]
    value = (
        replace(item.batch_identity, institution_id="000110")
        if field == "batch_identity"
        else "synthetic-other-run"
        if field == "run_id"
        else digest("different:" + field)
    )
    receipt = replace(receipt, eligible_inputs=(replace(item, **{field: value}),))
    with pytest.raises(InputNotQualifiedError):
        require_qualified_manifest(selected, receipt)


def test_synthetic_mode_cannot_become_production_by_matching_receipt() -> None:
    _, receipt, fixed = qualification_fixture()
    with pytest.raises(InputNotQualifiedError):
        require_qualified_manifest(fixed.manifest, receipt)


def test_other_source_cannot_be_promoted_by_qualification_receipt() -> None:
    selected, receipt, _ = qualification_fixture()
    item = replace(
        selected.inputs[0],
        batch_identity=replace(
            selected.inputs[0].batch_identity,
            source_resource_id="synthetic-secondary-source",
        ),
    )
    provisional = replace(selected, inputs=(item,))
    changed = replace(
        provisional, manifest_sha256=sha256(canonical_manifest(provisional)).hexdigest()
    )
    with pytest.raises(InputNotQualifiedError):
        require_qualified_manifest(changed, replace(receipt, eligible_inputs=(item,)))


def test_corrupt_manifest_uses_safe_qualification_error() -> None:
    selected, receipt, _ = qualification_fixture()
    with pytest.raises(InputNotQualifiedError) as caught:
        require_qualified_manifest(replace(selected, manifest_sha256=digest("corrupt")), receipt)
    assert caught.value.code == "report.input_not_qualified"
    assert caught.value.__context__ is None and caught.value.__cause__ is None


@pytest.mark.parametrize(
    "field",
    (
        "task7_ready_sha256",
        "task9_handoff_sha256",
        "campaign_manifest_sha256",
    ),
)
def test_missing_receipt_digest_is_refused_even_if_object_was_tampered(field: str) -> None:
    selected, receipt, _ = qualification_fixture()
    object.__setattr__(receipt, field, "")
    with pytest.raises(InputNotQualifiedError):
        require_qualified_manifest(selected, receipt)
