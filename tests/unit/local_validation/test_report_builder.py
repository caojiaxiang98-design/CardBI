"""SYNTHETIC local manifests; no durable authority, source, files or database."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import importlib
import json

import pytest

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_facts import FixedInputBundle, FixedInputRow, InputEvidence
from cardbi.contracts.report_input import (
    BuildMode,
    DateWindow,
    DependencyVersion,
    InputSelection,
    ReportInputManifest,
    SnapshotContractError,
    SourceTimeState,
    canonical_manifest,
)
from cardbi.contracts.report_metrics import ReportRequest
from cardbi.ingestion.card_order2.models import TransactionStatus
from cardbi.local_validation.contracts import (
    LOCAL_REPORT_INPUT_VERSION,
    LocalInputReceipt,
    LocalLaunchKey,
    LocalMerchantKey,
    LocalReportEnvelope,
    LocalReportSpec,
    LocalReuseKey,
)
from cardbi.metrics.definitions import metric_dependencies
from tests.helpers.local_validation import AUB, SWIFTPASS, WINDOW, filters
from tests.helpers.report_snapshots import digest, persisted_record

SYNTHETIC = True
COMMITTED = datetime(2026, 10, 19, tzinfo=UTC)
GENERATED = datetime(2026, 10, 19, 1, tzinfo=UTC)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def seal(manifest):
    return replace(manifest, manifest_sha256=sha256(canonical_manifest(manifest)).hexdigest())


def spec(**changes):
    return replace(LocalReportSpec(WINDOW, None, (AUB, SWIFTPASS), filters()), **changes)


def fixture(days=(17, 18), *, empty=False):
    """8 accepted / 10 raw; 7 terminal, USD 40/37 and HKD 17/12 attempt/success."""
    selections, evidence, rows, receipts = [], [], [], []
    for day in days:
        for institution in (AUB, SWIFTPASS):
            entries = (
                {
                    (17, AUB): (
                        ("0003/branch", "USD", "10.00", True, "消费"),
                        ("0003/branch", "USD", "3.00", False, "消费"),
                        ("other", "USD", "99.00", True, "退货"),
                        ("", "HKD", "4.00", True, "消费"),
                    ),
                    (17, SWIFTPASS): (
                        ("0003/branch", "USD", "20.00", True, "消费"),
                        ("other", "HKD", "5.00", False, "消费"),
                    ),
                    (18, AUB): (("other", "USD", "7.00", True, "消费"),),
                    (18, SWIFTPASS): (("0003/branch", "HKD", "8.00", True, "消费"),),
                }.get((day, institution), ())
                if not empty
                else ()
            )
            records = []
            label = f"{day}:{institution}"
            raw = digest("local-raw:" + label)
            attempt = "synthetic-attempt-" + label
            for index, (mid, currency, amount, success, kind) in enumerate(entries):
                key, content = digest(f"key:{label}:{index}"), digest(f"content:{label}:{index}")
                framed = sha256()
                for part in ("cardbi.card-order2.row-version.v1", key, content):
                    value = part.encode()
                    framed.update(len(value).to_bytes(8, "big"))
                    framed.update(value)
                records.append(
                    replace(
                        persisted_record(),
                        row_number=index + 1,
                        candidate_key_digest=key,
                        canonical_digest=content,
                        row_version_id=framed.hexdigest(),
                        source_resource_id="card_order2.v1",
                        institution_id=institution,
                        first_observed_run_id=attempt,
                        raw_sha256=raw,
                        transaction_time_source_text=f"2026/10/{day} 12:34",
                        transaction_time_utc=datetime(2026, 10, day, 4, 34, tzinfo=UTC),
                        merchant_id=mid,
                        currency=currency,
                        amount=Decimal(amount),
                        amount_text=amount,
                        status=TransactionStatus.SUCCESS if success else TransactionStatus.FAILED,
                        transaction_type=kind,
                        card_type="Visa",
                        payment_channel_id="pc1",
                        owning_channel_id="oc1",
                        payment_type_id="pay1",
                        three_ds_fee_tag="non 3DS",
                    )
                )
            chosen = InputSelection(
                BatchIdentity("card_order2.v1", institution, date(2026, 10, day)),
                digest("input:" + label),
                attempt,
                raw,
                sha256(encoded(sorted(r.canonical_digest for r in records))).hexdigest(),
            )
            member = sha256(
                encoded(
                    {
                        "domain": "cardbi.report-members.v1",
                        "input_version_id": chosen.input_version_id,
                        "row_version_ids": sorted(r.row_version_id for r in records),
                    }
                )
            ).hexdigest()
            duplicates = 2 if records and (day, institution) == (17, AUB) else 0
            selections.append(chosen)
            evidence.append(
                InputEvidence(
                    chosen,
                    COMMITTED,
                    len(records) + duplicates,
                    len(records) + duplicates,
                    len(records),
                    duplicates,
                    0,
                    0,
                    member,
                    True,
                )
            )
            rows.extend(
                FixedInputRow(r, chosen, len(selections), COMMITTED, COMMITTED) for r in records
            )
            reuse = LocalReuseKey(
                LocalLaunchKey(
                    BuildMode.LOCAL_NONFORMAL, "card_order2.v1", institution, date(2026, 10, day)
                ),
                "synthetic-binding",
                digest("artifact"),
                digest("capability"),
                "parser-v1",
                "dedup-v1",
            )
            receipts.append(
                LocalInputReceipt(
                    "synthetic-receipt-" + label,
                    chosen.input_version_id,
                    attempt,
                    reuse,
                    raw,
                    chosen.accepted_content_sha256,
                    member,
                    COMMITTED,
                    len(records) + duplicates,
                    len(records),
                    duplicates,
                )
            )
    manifest = seal(
        ReportInputManifest(
            LOCAL_REPORT_INPUT_VERSION,
            BuildMode.LOCAL_NONFORMAL,
            tuple(selections),
            metric_dependencies(),
            COMMITTED,
            SourceTimeState.TIMEZONE_UNCONFIRMED,
            None,
            None,
            "0" * 64,
        )
    )
    return FixedInputBundle(manifest, tuple(evidence), tuple(rows)), tuple(receipts)


class FixedReader:
    """Only the authenticated read boundary is replaced; all transforms are real."""

    def __init__(self, bundle):
        self.bundle = bundle

    def read_fixed(self, receipts):
        return self.bundle


def builder(bundle):
    module = importlib.import_module("cardbi.local_validation.report_builder")
    return module.LocalReportBuilder(FixedReader(bundle), clock=lambda: GENERATED)


def module(envelope, name):
    return next(m for c in envelope.model.chapters for m in c.modules if m.module_id == name)


def metric(envelope, name, currency=None):
    return next(
        m
        for row in module(envelope, "overview").rows
        for m in row.metrics
        if m.metric_id == name and m.currency == currency
    )


def test_builder_uses_local_evidence_without_synthetic_or_formal_qualification():
    bundle, receipts = fixture()
    result = builder(bundle).build(receipts, spec())
    assert isinstance(result, LocalReportEnvelope)
    assert result.mode is BuildMode.LOCAL_NONFORMAL
    assert result.provenance.qualification_proven is False
    assert result.provenance.source_time_interpretation == "Asia/Shanghai"
    assert result.provenance.receipts == receipts
    assert result.model.coverage.current_complete
    assert metric(result, "source.raw_count").value == 10
    assert metric(result, "source.accepted_count").value == 8
    assert metric(result, "source.duplicate_ratio").value == Decimal("0.2")
    assert metric(result, "consumption.terminal_count").value == 7
    assert metric(result, "consumption.success_count").value == 5
    assert metric(result, "consumption.failed_count").value == 2
    assert metric(result, "consumption.attempt_amount", "USD").value == Decimal("40.00")
    assert metric(result, "consumption.success_amount", "USD").value == Decimal("37.00")
    assert metric(result, "consumption.attempt_amount", "HKD").value == Decimal("17.00")
    assert metric(result, "consumption.success_amount", "HKD").value == Decimal("12.00")
    assert module(result, "source-hour").capability.state.value == "degraded"
    for name in ("wallet", "issuer", "fraud-trace", "currency-amount-buckets"):
        assert module(result, name).capability.state.value == "unavailable"


def test_composite_selection_changes_identity_and_metrics_without_prefiltering_quality():
    bundle, receipts = fixture()
    service = builder(bundle)
    aub = service.build(receipts, spec(merchant_keys=(LocalMerchantKey(AUB, "0003/branch"),)))
    swift = service.build(
        receipts, spec(merchant_keys=(LocalMerchantKey(SWIFTPASS, "0003/branch"),))
    )
    assert aub.model.request.filters == swift.model.request.filters
    assert aub.snapshot_id != swift.snapshot_id
    assert aub.model.request.report_id != swift.model.request.report_id
    assert aub.model.manifest_sha256 != swift.model.manifest_sha256
    assert metric(aub, "consumption.terminal_count").value == 2
    assert metric(aub, "consumption.attempt_amount", "USD").value == Decimal("13.00")
    assert metric(swift, "consumption.success_count").value == 2
    assert metric(swift, "consumption.success_amount", "HKD").value == Decimal("8.00")
    assert metric(aub, "source.raw_count").value == metric(swift, "source.raw_count").value == 10
    assert {
        (r.dimensions.institution_id, r.dimensions.merchant_id)
        for r in module(aub, "merchant").rows
    } == {(AUB, "0003/branch")}


def test_filtered_true_zero_and_complete_source_zero_keep_ratio_unavailable():
    bundle, receipts = fixture()
    selected = spec(
        filters=replace(filters(), currencies=("HKD",)),
        merchant_keys=(LocalMerchantKey(AUB, "0003/branch"),),
    )
    result = builder(bundle).build(receipts, selected)
    assert result.model.coverage.current_complete
    assert metric(result, "consumption.terminal_count").value == 0
    assert metric(result, "consumption.success_amount", "HKD").value == Decimal("0.00")
    assert metric(result, "consumption.terminal_success_rate").reason_codes == ("ZERO_DENOMINATOR",)
    zero, zero_receipts = fixture(empty=True)
    assert (
        metric(builder(zero).build(zero_receipts, spec()), "consumption.terminal_count").value == 0
    )


@pytest.mark.parametrize(
    "change",
    (
        "missing",
        "extra",
        "wrong-mode",
        "digest",
        "receipt",
        "member",
        "dependencies",
        "partial",
        "wrong-day",
    ),
)
def test_input_scope_receipts_versions_and_members_fail_closed(change):
    bundle, receipts = fixture(
        days=(17,) if change == "missing" else (16, 17, 18) if change == "extra" else (17, 18)
    )
    if change == "wrong-mode":
        bundle = replace(
            bundle,
            manifest=seal(
                replace(
                    bundle.manifest,
                    mode=BuildMode.SYNTHETIC,
                    contract_version="cardbi.report-input.v1",
                )
            ),
        )
    elif change == "digest":
        object.__setattr__(bundle.manifest, "manifest_sha256", digest("wrong"))
    elif change == "receipt":
        receipts = (replace(receipts[0], raw_sha256=digest("wrong")), *receipts[1:])
    elif change == "member":
        bundle = replace(
            bundle,
            evidence=(
                replace(bundle.evidence[0], member_sha256=digest("wrong")),
                *bundle.evidence[1:],
            ),
        )
    elif change == "dependencies":
        dependencies = (
            DependencyVersion("metric:consumption.terminal_count", "v1", digest("wrong")),
        )
        bundle = replace(bundle, manifest=seal(replace(bundle.manifest, dependencies=dependencies)))
    elif change == "partial":
        bundle = replace(
            bundle, evidence=(replace(bundle.evidence[0], complete=False), *bundle.evidence[1:])
        )
    elif change == "wrong-day":
        receipts = (
            replace(
                receipts[0],
                reuse_key=replace(
                    receipts[0].reuse_key,
                    launch_key=replace(
                        receipts[0].reuse_key.launch_key, business_date=date(2026, 10, 16)
                    ),
                ),
            ),
            *receipts[1:],
        )
    with pytest.raises(SnapshotContractError):
        builder(bundle).build(receipts, spec())


def test_repeated_build_is_byte_stable_and_binds_receipt_versions_and_all_filters():
    bundle, receipts = fixture()
    first = builder(bundle).build(receipts, spec())
    reordered = builder(bundle).build(tuple(reversed(receipts)), spec())
    assert first == reordered
    assert first.provenance.generated_at_utc == GENERATED
    assert first.model.cutoff_utc == COMMITTED
    assert first.provenance.generated_at_utc != first.model.cutoff_utc
    changed = (
        replace(receipts[0], reuse_key=replace(receipts[0].reuse_key, parser_version="parser-v2")),
        *receipts[1:],
    )
    second = builder(bundle).build(changed, spec())
    assert first.snapshot_id != second.snapshot_id
    assert first.model.request.report_id == second.model.request.report_id
    assert metric(first, "consumption.terminal_count").value == 7
    assert (
        first.snapshot_id
        != builder(bundle)
        .build(receipts, spec(filters=replace(filters(), currencies=("USD",))))
        .snapshot_id
    )


@pytest.mark.parametrize("tamper", ("day", "run", "raw"))
def test_input_members_must_belong_to_their_receipt_unit_and_original_provenance(tamper):
    bundle, receipts = fixture()
    row = bundle.rows[0]
    changes = {
        "day": {"transaction_time_source_text": "2026/10/16 12:34"},
        "run": {"first_observed_run_id": "synthetic-different-run"},
        "raw": {"raw_sha256": digest("different-raw")},
    }[tamper]
    bundle = replace(
        bundle, rows=(replace(row, record=replace(row.record, **changes)), *bundle.rows[1:])
    )
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        builder(bundle).build(receipts, spec())


@pytest.mark.parametrize(
    "dimension",
    (
        "merchant",
        "currency",
        "payment_channel",
        "owning_channel",
        "payment_type",
        "card_type",
        "three_ds",
    ),
)
def test_nonempty_filter_values_are_rechecked_against_complete_input_options(dimension):
    bundle, receipts = fixture()
    fields = {
        "currency": "currencies",
        "payment_channel": "payment_channel_ids",
        "owning_channel": "owning_channel_ids",
        "payment_type": "payment_type_ids",
        "card_type": "card_types",
        "three_ds": "three_ds_tags",
    }
    selected = (
        spec(merchant_keys=(LocalMerchantKey(AUB, "missing"),))
        if dimension == "merchant"
        else spec(
            filters=replace(
                filters(), **{fields[dimension]: ("EUR" if dimension == "currency" else "missing",)}
            )
        )
    )
    with pytest.raises(SnapshotContractError, match="UNKNOWN_DIMENSION"):
        builder(bundle).build(receipts, selected)


def test_comparison_needs_equal_prior_complete_windows_and_explicit_currency_scope():
    bundle, receipts = fixture(days=(15, 16, 17, 18))
    comparison = DateWindow(date(2026, 10, 15), date(2026, 10, 16))
    selected = spec(
        comparison_window=comparison, filters=replace(filters(), currencies=("USD", "HKD"))
    )
    result = builder(bundle).build(receipts, selected)
    assert result.model.coverage.comparison_complete
    assert len(module(result, "period-comparison").rows) == 2
    assert (
        not builder(bundle)
        .build(receipts, spec(comparison_window=comparison))
        .model.coverage.comparison_complete
    )
    with pytest.raises(SnapshotContractError, match="INVALID_WINDOW"):
        builder(bundle).build(
            receipts, spec(comparison_window=DateWindow(comparison.start, comparison.start))
        )


def test_one_day_remains_observation_and_missing_comparison_day_is_not_a_report():
    bundle, receipts = fixture(days=(17,))
    window = DateWindow(WINDOW.start, WINDOW.start)
    result = builder(bundle).build(receipts, spec(window=window, filters=filters(window)))
    assert not result.model.coverage.continuous
    assert module(result, "daily").capability.state.value == "unavailable"
    with pytest.raises(SnapshotContractError):
        builder(bundle).build(
            receipts, spec(comparison_window=DateWindow(date(2026, 10, 15), date(2026, 10, 16)))
        )


def test_default_capability_policy_still_requires_primary_qualification():
    from cardbi.contracts.report_models import CapabilityEvidence
    from cardbi.reporting.capabilities import evaluate_capabilities
    from cardbi.reporting.coverage import evaluate_coverage

    bundle, _ = fixture()
    # Local source evidence must not need a counterfeit qualification, but the
    # existing formal primary-source gate must remain unchanged.
    from cardbi.reporting.qualification import PRIMARY_TRANSACTION_SOURCE
    from tests.unit.reporting.test_coverage import synthetic_bundle, report_request

    formal = synthetic_bundle(((1, "000109"), (2, "000109")), source=PRIMARY_TRANSACTION_SOURCE)
    evidence = CapabilityEvidence(
        formal.manifest.inputs, SourceTimeState.TIMEZONE_UNCONFIRMED, None, (), (), (), (), None
    )
    caps = evaluate_capabilities(evaluate_coverage(formal, report_request()), evidence)
    assert next(c for c in caps if c.module_id == "overview").reason_codes == ("UNQUALIFIED_INPUT",)
    local_evidence = replace(evidence, source_inputs=bundle.manifest.inputs)
    req = ReportRequest("synthetic-local-report", WINDOW, None, filters())
    caps = evaluate_capabilities(
        evaluate_coverage(bundle, req), local_evidence, mode=BuildMode.LOCAL_NONFORMAL
    )
    assert next(c for c in caps if c.module_id == "overview").state.value == "available"


def test_formal_publisher_cannot_accept_local_envelope():
    from cardbi.contracts.report_snapshot import PublicationExpectation
    from cardbi.reporting.publication import PublicationService

    class NoEffects:
        def __getattr__(self, name):
            raise AssertionError("unexpected formal publication access")

    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    with pytest.raises(SnapshotContractError, match="INVALID_CONTRACT"):
        PublicationService(NoEffects()).publish(envelope, PublicationExpectation(None, 0))


def test_same_scope_after_dependency_change_retains_original_envelope_and_html():
    from cardbi.local_validation.rendering import render_local_html

    bundle, receipts = fixture()
    original = builder(bundle).build(receipts, spec())
    old_html = render_local_html(original)
    changed = replace(
        bundle,
        manifest=seal(
            replace(
                bundle.manifest,
                dependencies=(
                    *bundle.manifest.dependencies,
                    DependencyVersion("mapping:synthetic-review", "v2", digest("new-mapping")),
                ),
            )
        ),
    )
    newer = builder(changed).build(receipts, spec())
    assert newer.snapshot_id != original.snapshot_id
    assert newer.model.request.report_id == original.model.request.report_id
    assert render_local_html(original) == old_html
    assert metric(original, "consumption.success_amount", "USD").value == Decimal("37.00")
    assert builder(bundle).build(receipts, spec()) == original


def test_full_local_request_digest_is_stable_for_plan_snapshot_handoff():
    from cardbi.local_validation.report_builder import local_report_request_sha256

    # Frozen API vector: full LocalReportSpec, independent of any report ID/input.
    assert local_report_request_sha256(spec()) == (
        "a870204ff6993d784391c749966a3ea1da2a6bb1a3208a726ec8111102ad8f52"
    )
    keys = (LocalMerchantKey(SWIFTPASS, "0003/branch"), LocalMerchantKey(AUB, "0003/branch"))
    assert local_report_request_sha256(spec(merchant_keys=keys)) == local_report_request_sha256(
        spec(merchant_keys=tuple(reversed(keys)))
    )
    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    binding = next(
        item for item in envelope.provenance.dependencies if item.kind == "local:report-request"
    )
    assert binding.sha256 == local_report_request_sha256(envelope.request)


def test_generation_time_is_actual_per_build_and_changes_snapshot_with_stable_report_series():
    from cardbi.local_validation.report_builder import LocalReportBuilder

    bundle, receipts = fixture()
    times = iter((GENERATED, GENERATED + timedelta(seconds=1)))
    service = LocalReportBuilder(FixedReader(bundle), clock=lambda: next(times))
    first = service.build(receipts, spec())
    second = service.build(receipts, spec())
    assert first.provenance.generated_at_utc == GENERATED
    assert second.provenance.generated_at_utc == GENERATED + timedelta(seconds=1)
    assert first.model.cutoff_utc == second.model.cutoff_utc == COMMITTED
    assert first.snapshot_id != second.snapshot_id
    assert first.model.request.report_id == second.model.request.report_id
    assert first.model.manifest_sha256 != second.model.manifest_sha256
    assert first == service.build(receipts, spec(), generated_at_utc=GENERATED)


@pytest.mark.parametrize("generated", (datetime(2026, 10, 19, 1), COMMITTED - timedelta(seconds=1)))
def test_invalid_or_preinput_generation_time_is_rejected(generated):
    bundle, receipts = fixture()
    with pytest.raises(SnapshotContractError, match="INVALID_TIME"):
        builder(bundle).build(receipts, spec(), generated_at_utc=generated)
