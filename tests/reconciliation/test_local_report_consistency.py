"""Local selection is replayed against full synthetic DWD, never filtered lineage."""

from dataclasses import replace

import pytest

from cardbi.contracts.report_input import CapabilityState, SnapshotContractError
from cardbi.local_validation.contracts import LocalMerchantKey
from cardbi.reporting.reconciliation import reconcile_snapshot
from cardbi.warehouse.dwd import build_dwd
from cardbi.warehouse.dws import aggregate_dws
from tests.helpers.local_validation import AUB
from tests.unit.local_validation.test_report_builder import (
    GENERATED,
    builder,
    fixture,
    metric,
    seal,
    spec,
)


def layers():
    from cardbi.local_validation.report_builder import bind_local_report_inputs
    from cardbi.warehouse.dws import CompositeMerchantSelection

    bundle, receipts = fixture()
    selected = spec(merchant_keys=(LocalMerchantKey(AUB, "0003/branch"),))
    envelope = builder(bundle).build(receipts, selected)
    bound = bind_local_report_inputs(bundle, receipts, selected, generated_at_utc=GENERATED)
    dwd = build_dwd(bound)
    dws = aggregate_dws(
        dwd,
        envelope.model.request,
        merchant_selection=CompositeMerchantSelection(((AUB, "0003/branch"),)),
    )
    return bound, dwd, dws, envelope


def test_full_membership_filtered_dws_local_capabilities_and_ads_reconcile():
    bundle, dwd, dws, envelope = layers()
    assert len(bundle.rows) == dwd.member_count == dwd.unique_fact_count == 8
    assert sum(c.success_count + c.failed_count for c in dws.cells) == 2
    assert metric(envelope, "source.raw_count").value == 10
    proof = reconcile_snapshot(bundle, dwd, dws, envelope.model)
    assert proof.passed and proof.snapshot_id == envelope.snapshot_id


@pytest.mark.parametrize("tamper", ("unfiltered-dws", "ads", "capability", "lineage"))
def test_local_reconciliation_rejects_scope_metrics_capabilities_and_lineage_tampering(tamper):
    bundle, dwd, dws, envelope = layers()
    model = envelope.model
    if tamper == "unfiltered-dws":
        dws = aggregate_dws(dwd, model.request)
    elif tamper in ("ads", "capability"):
        chapter = model.chapters[0]
        overview = chapter.modules[0]
        if tamper == "ads":
            row = overview.rows[0]
            overview = replace(
                overview,
                rows=(
                    replace(row, metrics=(replace(row.metrics[0], value=999), *row.metrics[1:])),
                ),
            )
        else:
            overview = replace(
                overview,
                capability=replace(
                    overview.capability,
                    state=CapabilityState.DEGRADED,
                    reason_codes=("MISSING_EVIDENCE",),
                ),
            )
        model = replace(
            model,
            chapters=(
                replace(chapter, modules=(overview, *chapter.modules[1:])),
                *model.chapters[1:],
            ),
        )
    else:
        fact = dwd.facts[0]
        dwd = replace(
            dwd,
            facts=(
                replace(fact, lineage=(replace(fact.lineage[0], batch_id=999),)),
                *dwd.facts[1:],
            ),
        )
    with pytest.raises(SnapshotContractError):
        reconcile_snapshot(bundle, dwd, dws, model)


def test_local_reconciliation_checks_deterministic_snapshot_identity():
    bundle, dwd, dws, envelope = layers()
    with pytest.raises(SnapshotContractError):
        reconcile_snapshot(bundle, dwd, dws, replace(envelope.model, snapshot_id="f" * 64))


def test_shared_composite_selection_empty_unknown_and_default_semantics():
    from cardbi.warehouse.dws import CompositeMerchantSelection

    bundle, dwd, dws, envelope = layers()
    default = aggregate_dws(dwd, envelope.model.request)
    assert next(m for m in default.totals if m.metric_id == "consumption.terminal_count").value == 7
    assert aggregate_dws(dwd, envelope.model.request, merchant_selection=None) == default
    empty = aggregate_dws(
        dwd, envelope.model.request, merchant_selection=CompositeMerchantSelection(())
    )
    assert empty.cells == ()
    assert next(m for m in empty.totals if m.metric_id == "consumption.terminal_count").value == 0
    for mid in ("", " ", "unknown"):
        with pytest.raises(SnapshotContractError):
            CompositeMerchantSelection(((AUB, mid),))


@pytest.mark.parametrize(
    "tamper,reason",
    (("digest", "DIGEST_MISMATCH"), ("missing", "MISSING_EVIDENCE"), ("timestamp", "INVALID_TIME")),
)
def test_local_reconciliation_rejects_invalid_generation_dependency(tamper, reason):
    from hashlib import sha256
    from cardbi.contracts.report_input import _canonical, _wire
    from cardbi.reporting.reconciliation import local_report_identity

    bundle, dwd, dws, envelope = layers()
    dependencies = tuple(
        (
            replace(item, sha256="f" * 64)
            if tamper == "digest"
            else replace(item, version="v1:invalid")
        )
        if item.kind == "local:report-generation"
        else item
        for item in bundle.manifest.dependencies
        if not (tamper == "missing" and item.kind == "local:report-generation")
    )
    tampered = replace(bundle, manifest=seal(replace(bundle.manifest, dependencies=dependencies)))
    binding = next(item for item in dependencies if item.kind == "local:report-request")
    request = replace(
        envelope.model.request,
        report_id=local_report_identity(binding.sha256),
    )
    snapshot_id = sha256(
        _canonical(
            {
                "domain": "cardbi.local-report-snapshot.v1",
                "value": _wire((tampered.manifest.manifest_sha256, request)),
            }
        )
    ).hexdigest()
    model = replace(
        envelope.model,
        request=request,
        snapshot_id=snapshot_id,
        manifest_sha256=tampered.manifest.manifest_sha256,
        dependency_versions=tuple(sorted(dependencies, key=lambda item: item.kind)),
    )
    with pytest.raises(SnapshotContractError, match=reason):
        reconcile_snapshot(tampered, dwd, dws, model)
