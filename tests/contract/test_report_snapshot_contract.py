"""S0 contract specification. RED/GREEN execution deferred by the user."""

import ast
from dataclasses import FrozenInstanceError, fields, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import inspect
import json
from pathlib import Path
import subprocess
import sys

import pytest

from cardbi.contracts import report_facts, report_input, report_metrics, report_models
from cardbi.contracts import report_ports, report_snapshot
from cardbi.contracts.report_input import (
    BuildMode,
    CapabilityState,
    DateWindow,
    DependencyVersion,
    SnapshotContractError,
    SourceTimeState,
    canonical_manifest,
    decimal_text,
    verify_manifest,
)
from cardbi.contracts.report_metrics import MetricValue
from cardbi.contracts.report_snapshot import snapshot_identity
from tests.helpers.report_snapshots import (
    CUTOFF,
    SYNTHETIC,
    WINDOW,
    digest,
    manifest,
    persisted_record,
    request,
    selection,
)


def test_manifest_is_canonical_and_immutable() -> None:
    original = manifest()
    reordered = manifest(tuple(reversed(original.inputs)), tuple(reversed(original.dependencies)))
    assert original == reordered
    assert canonical_manifest(original) == canonical_manifest(reordered)
    assert sha256(canonical_manifest(original)).hexdigest() == original.manifest_sha256
    verify_manifest(original)
    with pytest.raises(FrozenInstanceError):
        original.qualification_id = "invented"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        original.inputs[0].run_id = "changed"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        original.inputs[0].batch_identity.institution_id = "changed"  # type: ignore[misc]


def test_canonical_wire_format_is_explicit() -> None:
    value = manifest((selection(),), (DependencyVersion("metric:count", "v1", digest("v1")),))
    expected = {
        "domain": "cardbi.report-input.v1",
        "contract_version": "cardbi.report-input.v1",
        "mode": "synthetic",
        "cutoff_utc": "2020-01-03T00:00:00.000000Z",
        "source_time_state": "timezone_unconfirmed",
        "confirmed_source_timezone": None,
        "qualification_id": None,
        "inputs": [
            {
                "batch_identity": {
                    "source_resource_id": "synthetic-card-order2",
                    "institution_id": "000109",
                    "business_date": "2020-01-01",
                },
                "input_version_id": selection().input_version_id,
                "run_id": selection().run_id,
                "raw_sha256": selection().raw_sha256,
                "accepted_content_sha256": selection().accepted_content_sha256,
            }
        ],
        "dependencies": [{"kind": "metric:count", "version": "v1", "sha256": digest("v1")}],
    }
    assert canonical_manifest(value) == json.dumps(
        expected,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    assert b"manifest_sha256" not in canonical_manifest(value)


@pytest.mark.parametrize(
    "change",
    [
        {"inputs": (selection(), replace(selection(), input_version_id=digest("other")))},
        {
            "dependencies": (
                DependencyVersion("metric:count", "v1", digest("a")),
                DependencyVersion("metric:count", "v2", digest("b")),
            )
        },
        {
            "dependencies": (
                DependencyVersion("mapping:bin", "v1", digest("a")),
                DependencyVersion("mapping:bin", "v1", digest("b")),
            )
        },
        {"cutoff_utc": datetime(2020, 1, 3)},
        {"cutoff_utc": datetime(2020, 1, 3, tzinfo=timezone(timedelta(hours=8)))},
        {"manifest_sha256": "A" * 64},
        {"manifest_sha256": "0" * 63},
        {"source_time_state": SourceTimeState.CONFIRMED},
        {"mode": BuildMode.QUALIFIED},
        {"qualification_id": "invented"},
        {"inputs": []},
        {"dependencies": {}},
        {"contract_version": "v2"},
    ],
)
def test_manifest_rejects_duplicate_unit_and_dependency(change: dict[str, object]) -> None:
    with pytest.raises(SnapshotContractError):
        replace(manifest(), **change)


def test_manifest_verification_rejects_forgery_and_preserves_ids() -> None:
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        verify_manifest(replace(manifest(), manifest_sha256=digest("forged")))
    assert manifest().inputs[0].batch_identity.institution_id == "000109"
    with pytest.raises(SnapshotContractError):
        replace(selection(), run_id="x" * 65)
    with pytest.raises(SnapshotContractError):
        replace(
            selection(),
            batch_identity=replace(selection().batch_identity, institution_id="x" * 129),
        )


def test_snapshot_identity_binds_request_and_versions() -> None:
    fixed = manifest()
    req = request()
    baseline = snapshot_identity(fixed, req)
    assert len(baseline) == 64
    assert baseline == snapshot_identity(manifest(tuple(reversed(fixed.inputs))), req)
    variants = [
        (manifest(cutoff=CUTOFF + timedelta(microseconds=1)), req),
        (
            manifest(
                dependencies=tuple(
                    replace(d, version="v2") if d.kind.startswith("metric:") else d
                    for d in fixed.dependencies
                )
            ),
            req,
        ),
        (
            manifest(
                dependencies=tuple(
                    replace(d, sha256=digest("new-map")) if d.kind.startswith("mapping:") else d
                    for d in fixed.dependencies
                )
            ),
            req,
        ),
        (fixed, replace(req, filters=replace(req.filters, currencies=("PHP",)))),
        (fixed, replace(req, comparison_window=DateWindow(date(2019, 1, 1), date(2019, 1, 2)))),
        (fixed, replace(req, report_id="synthetic-other")),
    ]
    assert all(snapshot_identity(m, r) != baseline for m, r in variants)
    with pytest.raises(SnapshotContractError):
        snapshot_identity(replace(fixed, manifest_sha256=digest("forged")), req)


def test_request_normalizes_allowlists_without_losing_case_or_zeroes() -> None:
    req = request()
    a = replace(req, filters=replace(req.filters, merchant_ids=("b", "A", "000109")))
    b = replace(req, filters=replace(req.filters, merchant_ids=("000109", "b", "A")))
    assert a == b
    assert snapshot_identity(manifest(), a) == snapshot_identity(manifest(), b)
    with pytest.raises(SnapshotContractError):
        replace(req.filters, institution_ids=())
    with pytest.raises(SnapshotContractError):
        replace(req.filters, currencies=["PHP"])  # type: ignore[arg-type]
    with pytest.raises(SnapshotContractError):
        replace(req, window=DateWindow(date(2020, 1, 2), date(2020, 1, 2)))
    with pytest.raises(SnapshotContractError):
        replace(req.filters, merchant_ids=("",))


def test_money_serialization_and_unavailable_zero_are_distinct() -> None:
    assert decimal_text(Decimal("0"), money=True) == "0.00"
    assert decimal_text(Decimal("-0.00"), money=True) == "0.00"
    assert decimal_text(Decimal("4682.88"), money=True) == "4682.88"
    assert decimal_text(Decimal("0.1234567890123456789")) == "0.1234567890123456789"
    assert decimal_text(Decimal("9" * 63 + ".99"), money=True).endswith(".99")
    for invalid in (0.0, Decimal("NaN"), Decimal("Infinity"), Decimal("0.001")):
        with pytest.raises(SnapshotContractError):
            decimal_text(invalid, money=True)  # type: ignore[arg-type]
    missing = MetricValue(
        "count", "v1", None, None, None, None, CapabilityState.UNAVAILABLE, ("MISSING_EVIDENCE",)
    )
    zero = MetricValue("count", "v1", 0, None, 0, None, CapabilityState.AVAILABLE, ())
    assert missing.value is None and zero.value == 0
    with pytest.raises(SnapshotContractError):
        replace(missing, value=0)
    with pytest.raises(SnapshotContractError):
        replace(zero, denominator=0)
    with pytest.raises(SnapshotContractError):
        replace(zero, value=0.0)  # type: ignore[arg-type]


def dimensions() -> report_facts.FactDimensions:
    return report_facts.FactDimensions(
        date(2020, 1, 1),
        0,
        "000109",
        "unknown",
        "unknown",
        "unknown",
        "PHP",
        "消费",
        "unknown",
        "unknown",
        "unknown",
        "unknown",
        "unknown",
    )


def test_facts_bind_lineage_and_never_promote_source_default_time() -> None:
    record = persisted_record()
    lineage = report_facts.FactLineage(
        selection().input_version_id,
        record.row_version_id,
        1,
        selection().run_id,
        selection().raw_sha256,
        record.transaction_time_utc,
        record.transaction_time_utc,
    )
    fact = report_facts.DwdFact(
        record, dimensions(), report_facts.TransactionKind.CONSUMPTION, None, (lineage,)
    )
    assert fact.confirmed_event_utc is None
    assert "synthetic source time" not in repr(fact)
    with pytest.raises(SnapshotContractError):
        replace(fact, lineage=[lineage])  # type: ignore[arg-type]
    with pytest.raises(SnapshotContractError):
        replace(fact, lineage=())
    with pytest.raises(SnapshotContractError):
        replace(fact, dimensions=replace(dimensions(), institution_id="other"))
    with pytest.raises(SnapshotContractError):
        replace(dimensions(), source_hour=24)
    with pytest.raises(SnapshotContractError):
        replace(dimensions(), merchant_id="")


def test_fixed_bundle_covers_exact_inputs_and_counts() -> None:
    one = manifest((selection(),))
    evidence = report_facts.InputEvidence(
        selection(), CUTOFF, 0, 0, 0, 0, 0, 0, digest("members-empty"), True
    )
    bundle = report_facts.FixedInputBundle(one, (evidence,), ())
    assert bundle.rows == ()
    with pytest.raises(SnapshotContractError):
        replace(bundle, evidence=())
    with pytest.raises(SnapshotContractError):
        replace(bundle, evidence=(evidence, evidence))
    with pytest.raises(SnapshotContractError):
        replace(evidence, accepted_count=1)
    with pytest.raises(SnapshotContractError):
        replace(
            bundle, evidence=(replace(evidence, committed_at_utc=CUTOFF + timedelta(seconds=1)),)
        )


def test_dws_bucket_approval_and_decimal_contracts() -> None:
    cell = report_metrics.DwsCell(dimensions(), 0, 0, Decimal("0.00"), Decimal("0.00"))
    with pytest.raises(SnapshotContractError):
        replace(cell, success_count=True)
    with pytest.raises(SnapshotContractError):
        replace(cell, attempt_amount=0.0)  # type: ignore[arg-type]
    with pytest.raises(SnapshotContractError):
        report_metrics.BucketDefinition("PHP", "v1", (Decimal("0.00"),), "")
    with pytest.raises(SnapshotContractError):
        report_metrics.BucketDefinition(
            "PHP", "v1", (Decimal("2.00"), Decimal("1.00")), digest("approval")
        )
    # This DTO validates a supplied receipt; S0 invents neither edges nor approval.
    approved = report_metrics.BucketDefinition(
        "PHP", "synthetic-v1", (Decimal("0.00"),), digest("synthetic-approval")
    )
    assert isinstance(approved.edges, tuple)


def test_public_model_is_eight_chapters_and_has_no_sensitive_payload() -> None:
    req = request()
    fixed = manifest()
    coverage = report_models.CoverageResult((), False, False, False, ("MISSING_EVIDENCE",))
    chapters = tuple(
        report_models.ChapterView(i, f"Synthetic chapter {i}", ()) for i in range(1, 9)
    )
    model = report_models.ReportViewModel(
        snapshot_identity(fixed, req),
        fixed.manifest_sha256,
        fixed.cutoff_utc,
        req,
        coverage,
        tuple(d for d in fixed.dependencies if d.kind.startswith("metric:")),
        fixed.dependencies,
        chapters,
        (),
    )
    assert [c.chapter_id for c in model.chapters] == list(range(1, 9))
    with pytest.raises(SnapshotContractError):
        replace(model, chapters=chapters[:7])
    with pytest.raises(SnapshotContractError):
        replace(model, chapters=list(chapters))  # type: ignore[arg-type]
    public_types = (
        report_models.ReportViewModel,
        report_models.ModuleView,
        report_models.DimensionRow,
        report_models.Conclusion,
        report_models.MetricReference,
    )
    forbidden = {
        "masked_card_group",
        "record",
        "authorization_code",
        "raw_values",
        "local_path",
        "credentials",
    }
    assert all(not (forbidden & {f.name for f in fields(t)}) for t in public_types)
    assert SYNTHETIC is True


def test_capability_evidence_has_no_default_approval() -> None:
    evidence = report_models.CapabilityEvidence(
        (), SourceTimeState.TIMEZONE_UNCONFIRMED, None, (), (), (), (), None
    )
    assert evidence.qualification_id is None
    with pytest.raises(SnapshotContractError):
        replace(evidence, source_time_state=SourceTimeState.CONFIRMED)
    with pytest.raises(SnapshotContractError):
        report_models.ModuleCapability("wallet", CapabilityState.UNAVAILABLE, (), ("wallet_type",))
    with pytest.raises(SnapshotContractError):
        report_models.Conclusion("claim", "fraud_proof", (), WINDOW, ())  # type: ignore[arg-type]


def test_qualification_build_publication_and_pages_fail_closed() -> None:
    fixed, req = manifest(), request()
    with pytest.raises(SnapshotContractError):
        report_snapshot.QualificationRecord(
            "q",
            "campaign",
            digest("c"),
            "",
            digest("h"),
            fixed.inputs,
            SourceTimeState.TIMEZONE_UNCONFIRMED,
            None,
        )
    identity = report_snapshot.BuildIdentity(
        snapshot_identity(fixed, req),
        req.report_id,
        fixed.manifest_sha256,
        report_snapshot.request_sha256(req),
        1,
    )
    pending = report_snapshot.BuildEvidence(
        identity, report_snapshot.BuildState.PENDING, (), (), None
    )
    assert pending.stage_digests == ()
    with pytest.raises(SnapshotContractError):
        replace(pending, state=report_snapshot.BuildState.FROZEN)
    with pytest.raises(SnapshotContractError):
        report_snapshot.PublicationExpectation(None, 1)
    with pytest.raises(SnapshotContractError):
        report_snapshot.PublishedReport(None, CapabilityState.AVAILABLE, ())
    with pytest.raises(SnapshotContractError):
        report_models.AuthorizedReadScope((), True, "synthetic-actor")
    with pytest.raises(SnapshotContractError):
        report_models.DetailQuery(req.filters, None, 0)
    scope = report_models.AuthorizedReadScope(("000109",), True, "synthetic-actor")
    query = report_models.DetailQuery(req.filters, None, 1)
    with pytest.raises(SnapshotContractError):
        report_models.DetailPage(
            identity.snapshot_id, replace(scope, detail_allowed=False), query, (), None
        )
    with pytest.raises(SnapshotContractError):
        report_models.DetailPage(
            identity.snapshot_id, replace(scope, institution_ids=("other",)), query, (), None
        )


@pytest.mark.parametrize(
    "protocol,signatures",
    [
        (report_ports.FixedInputReader, {"read": ("self", "manifest")}),
        (report_ports.QualificationReader, {"get": ("self", "qualification_id")}),
        (
            report_ports.SnapshotBuildRepository,
            {
                "begin": ("self", "manifest", "request"),
                "inspect_build": ("self", "snapshot_id"),
                "store_dwd": ("self", "identity", "result"),
                "store_dws": ("self", "identity", "result"),
                "store_ads": ("self", "identity", "model"),
                "validate": ("self", "identity", "proof"),
                "freeze": ("self", "identity", "proof"),
                "record_failure": ("self", "identity", "safe_code"),
            },
        ),
        (
            report_ports.PublicationRepository,
            {
                "publish": ("self", "snapshot", "expected"),
                "inspect_publication": ("self", "report_id", "snapshot_id"),
                "resolve": ("self", "report_id", "snapshot_id"),
            },
        ),
        (
            report_ports.PublishedDetailReader,
            {
                "details": ("self", "snapshot_id", "scope", "query"),
                "card_groups": ("self", "snapshot_id", "scope", "query"),
            },
        ),
    ],
)
def test_protocol_signatures_are_frozen(
    protocol: type, signatures: dict[str, tuple[str, ...]]
) -> None:
    for name, parameters in signatures.items():
        signature = inspect.signature(getattr(protocol, name))
        assert tuple(signature.parameters) == parameters
        for parameter in signature.parameters.values():
            expected = (
                None
                if name == "resolve" and parameter.name == "snapshot_id"
                else inspect.Parameter.empty
            )
            assert parameter.default is expected
        assert signature.return_annotation is not inspect.Signature.empty


def test_contracts_have_no_runtime_infrastructure_imports() -> None:
    script = """
import sys
from cardbi.contracts import report_input, report_facts, report_metrics
from cardbi.contracts import report_models, report_snapshot, report_ports
blocked = ('sqlalchemy', 'pymysql', 'cardbi.persistence', 'cardbi.connector',
           'cardbi.operations', 'cardbi.config', 'cardbi.ingestion')
assert not any(name == prefix or name.startswith(prefix + '.')
               for name in sys.modules for prefix in blocked)
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, check=False)
    assert result.returncode == 0, "contract import boundary failed"
    for module in (
        report_input,
        report_facts,
        report_metrics,
        report_models,
        report_snapshot,
        report_ports,
    ):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        assert not any(
            isinstance(node, (ast.AsyncFunctionDef, ast.Await)) for node in ast.walk(tree)
        )


def test_errors_are_allowlisted_and_do_not_echo_values() -> None:
    with pytest.raises(SnapshotContractError) as caught:
        replace(selection(), raw_sha256="sensitive-placeholder")
    assert "sensitive-placeholder" not in str(caught.value)
    assert "sensitive-placeholder" not in repr(caught.value)
    with pytest.raises(SnapshotContractError):
        SnapshotContractError("arbitrary-sensitive-message")


def test_fixed_field_sets_and_enums() -> None:
    expected = {
        report_input.DateWindow: "start end",
        report_input.InputSelection: "batch_identity input_version_id run_id raw_sha256 accepted_content_sha256",
        report_input.DependencyVersion: "kind version sha256",
        report_input.ReportInputManifest: "contract_version mode inputs dependencies cutoff_utc source_time_state confirmed_source_timezone qualification_id manifest_sha256",
        report_facts.InputEvidence: "selection committed_at_utc raw_count parsed_count accepted_count duplicate_count conflict_count quarantined_count member_sha256 complete",
        report_facts.FixedInputBundle: "manifest evidence rows",
        report_facts.FixedInputRow: "record selection batch_id observed_at_utc committed_at_utc",
        report_facts.FactDimensions: "business_date source_hour institution_id payment_channel_id owning_channel_id merchant_id currency transaction_type card_type bin6 three_ds_tag payment_type_id response_code",
        report_facts.FactLineage: "input_version_id row_version_id batch_id run_id raw_sha256 observed_at_utc committed_at_utc",
        report_facts.DwdFact: "record dimensions kind confirmed_event_utc lineage",
        report_facts.DwdResult: "facts unique_fact_count member_count facts_sha256",
        report_metrics.ReportFilters: "window institution_ids payment_channel_ids owning_channel_ids merchant_ids currencies transaction_types card_types three_ds_tags payment_type_ids",
        report_metrics.ReportRequest: "report_id window comparison_window filters",
        report_metrics.MetricDefinition: "metric_id version population unit dimensions",
        report_metrics.MetricValue: "metric_id version numerator denominator value currency state reason_codes",
        report_metrics.DwsCell: "dimensions success_count failed_count attempt_amount success_amount",
        report_metrics.CardGroupCell: "masked_card_group cell",
        report_metrics.DwsResult: "cells card_groups totals dws_sha256",
        report_metrics.BucketDefinition: "currency version edges approval_sha256",
        report_models.CoverageCell: "batch_identity input_version_id state reason_codes",
        report_models.CoverageResult: "cells current_complete comparison_complete continuous reason_codes",
        report_models.CapabilityEvidence: "source_inputs source_time_state confirmed_source_timezone mapping_versions event_inputs bucket_approval_sha256s rule_approval_sha256s qualification_id",
        report_models.ModuleCapability: "module_id state reason_codes required_fields",
        report_models.MetricReference: "metric_id version",
        report_models.DimensionRow: "window group_by dimensions metrics",
        report_models.ModuleView: "module_id capability metric_references rows",
        report_models.ChapterView: "chapter_id title modules",
        report_models.Conclusion: "conclusion_id kind metric_references window limitations",
        report_models.ReportViewModel: (
            "snapshot_id manifest_sha256 cutoff_utc request coverage metric_versions "
            "dependency_versions chapters conclusions"
        ),
        report_models.AuthorizedReadScope: "institution_ids detail_allowed actor_ref",
        report_models.DetailQuery: "filters after_fact_id page_size",
        report_models.DetailRow: "fact_id dimensions kind confirmed_event_utc amount status",
        report_models.DetailPage: "snapshot_id scope query rows next_fact_id",
        report_models.CardGroupPage: "snapshot_id scope query rows next_fact_id",
        report_snapshot.QualificationRecord: "qualification_id campaign_id campaign_manifest_sha256 task7_ready_sha256 task9_handoff_sha256 eligible_inputs source_time_state confirmed_source_timezone",
        report_snapshot.BuildIdentity: "snapshot_id report_id manifest_sha256 request_sha256 build_sequence",
        report_snapshot.BuildEvidence: "identity state completed_stages stage_digests safe_failure_code",
        report_snapshot.ValidationProof: "snapshot_id manifest_sha256 layer_digests reconciliation_sha256 passed",
        report_snapshot.FrozenSnapshot: "identity content_sha256 model",
        report_snapshot.PublicationExpectation: "snapshot_id revision",
        report_snapshot.PublicationResult: "report_id snapshot_id revision audit_sha256",
        report_snapshot.PublicationEvidence: "audit_result current_pointer frozen_content_sha256 contradictory",
        report_snapshot.PublishedReport: "snapshot state reason_codes",
    }
    for cls, names in expected.items():
        assert tuple(f.name for f in fields(cls)) == tuple(names.split())
        assert cls.__dataclass_params__.frozen is True
        assert hasattr(cls, "__slots__")
    assert {e.value for e in BuildMode} == {"synthetic", "qualified", "local_nonformal"}
    assert {e.value for e in SourceTimeState} == {"timezone_unconfirmed", "confirmed"}
    assert {e.value for e in CapabilityState} == {"available", "degraded", "unavailable"}
    assert {e.value for e in report_snapshot.BuildState} == {
        "pending",
        "building",
        "validated",
        "frozen",
        "failed",
    }
    assert {e.value for e in report_facts.TransactionKind} == {
        "consumption",
        "return",
        "refund",
        "preauthorization",
        "unknown",
    }
    assert {e.value for e in report_models.ConclusionKind} == {"fact", "needs_review"}
    assert tuple(e.value for e in report_snapshot.BuildStage) == ("dwd", "dws", "ads", "validation")


def test_snapshot_canonical_payload_is_explicit() -> None:
    fixed, req = manifest(), request()
    request_wire = {
        "report_id": "synthetic-report",
        "window": {"start": "2020-01-01", "end": "2020-01-02"},
        "comparison_window": None,
        "filters": {
            "window": {"start": "2020-01-01", "end": "2020-01-02"},
            "institution_ids": ["000109"],
            "payment_channel_ids": [],
            "owning_channel_ids": [],
            "merchant_ids": [],
            "currencies": [],
            "transaction_types": [],
            "card_types": [],
            "three_ds_tags": [],
            "payment_type_ids": [],
        },
    }
    payload = {
        "domain": "cardbi.report-snapshot.v1",
        "contract_version": "cardbi.report-input.v1",
        "manifest_sha256": fixed.manifest_sha256,
        "request": request_wire,
        "dependencies": [
            {"kind": d.kind, "version": d.version, "sha256": d.sha256} for d in fixed.dependencies
        ],
    }

    def encode(value: object) -> bytes:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")

    assert snapshot_identity(fixed, req) == sha256(encode(payload)).hexdigest()
    assert (
        report_snapshot.request_sha256(req)
        == sha256(
            encode(
                {
                    "domain": "cardbi.report-request.v1",
                    "request": request_wire,
                }
            )
        ).hexdigest()
    )


def test_qualified_and_confirmed_dtos_require_explicit_receipts() -> None:
    provisional = replace(
        manifest(),
        mode=BuildMode.QUALIFIED,
        qualification_id="synthetic-q",
        source_time_state=SourceTimeState.CONFIRMED,
        confirmed_source_timezone="Asia/Shanghai",
    )
    fixed = replace(
        provisional, manifest_sha256=sha256(canonical_manifest(provisional)).hexdigest()
    )
    verify_manifest(fixed)
    receipt = report_snapshot.QualificationRecord(
        "synthetic-q",
        "synthetic-campaign",
        digest("campaign"),
        digest("synthetic-task7"),
        digest("synthetic-task9"),
        fixed.inputs,
        SourceTimeState.CONFIRMED,
        "Asia/Shanghai",
    )
    assert receipt.eligible_inputs == fixed.inputs
    # A synthetic receipt demonstrates structure only; no production repository exists in S0.
    assert fixed.qualification_id == receipt.qualification_id
    with pytest.raises(SnapshotContractError):
        replace(fixed, confirmed_source_timezone="synthetic-invalid-zone")
    with pytest.raises(SnapshotContractError):
        replace(receipt, task9_handoff_sha256="")
    with pytest.raises(SnapshotContractError):
        replace(
            manifest(),
            source_time_state=SourceTimeState.CONFIRMED,
            confirmed_source_timezone="Asia/Shanghai",
        )


def test_nested_mutability_and_stage_order_are_refused() -> None:
    identity = report_snapshot.BuildIdentity(
        digest("snapshot"), "synthetic-report", digest("manifest"), digest("request"), 1
    )
    with pytest.raises(SnapshotContractError):
        report_snapshot.BuildEvidence(
            identity,
            report_snapshot.BuildState.BUILDING,
            (report_snapshot.BuildStage.DWS,),
            (digest("dws"),),
            None,
        )
    with pytest.raises(SnapshotContractError):
        report_snapshot.BuildEvidence(
            identity, report_snapshot.BuildState.FAILED, (), (), "sensitive"
        )
    with pytest.raises(SnapshotContractError):
        report_snapshot.BuildEvidence(identity, report_snapshot.BuildState.VALIDATED, (), (), None)
    with pytest.raises(SnapshotContractError):
        report_snapshot.ValidationProof(
            identity.snapshot_id, identity.manifest_sha256, (digest("dwd"),), digest("proof"), True
        )
    valid = report_snapshot.BuildEvidence(
        identity,
        report_snapshot.BuildState.VALIDATED,
        tuple(report_snapshot.BuildStage),
        tuple(digest(stage.value) for stage in report_snapshot.BuildStage),
        None,
    )
    with pytest.raises(FrozenInstanceError):
        valid.stage_digests = ()  # type: ignore[misc]
    with pytest.raises(SnapshotContractError):
        replace(valid, stage_digests=list(valid.stage_digests))  # type: ignore[arg-type]
    assert report_snapshot.PublicationExpectation(None, 0).snapshot_id is None
    result = report_snapshot.PublicationResult(
        "synthetic-report", identity.snapshot_id, 1, digest("audit")
    )
    with pytest.raises(SnapshotContractError):
        report_snapshot.PublicationEvidence(
            result,
            report_snapshot.PublicationExpectation(result.snapshot_id, 2),
            digest("content"),
            False,
        )
    historical = report_snapshot.PublicationEvidence(
        result, report_snapshot.PublicationExpectation(digest("newer"), 2), digest("content"), False
    )
    assert historical.audit_result == result


def test_money_context_cannot_round_or_overflow_silently() -> None:
    from decimal import localcontext

    with localcontext() as context:
        context.prec = 3
        large = Decimal("9" * 63 + ".99")
        assert decimal_text(large, money=True) == "9" * 63 + ".99"
        with pytest.raises(SnapshotContractError):
            decimal_text(Decimal("1" + "0" * 63 + ".00"), money=True)
        with pytest.raises(SnapshotContractError):
            decimal_text(Decimal("1.0001"), money=True)
    money = MetricValue(
        "amount", "v1", Decimal("0.00"), None, Decimal("0.00"), "PHP", CapabilityState.AVAILABLE, ()
    )
    assert money.value == Decimal("0.00")
    with pytest.raises(SnapshotContractError):
        replace(money, value=0)


def test_module_references_currency_and_unavailable_rows_are_checked() -> None:
    ref = report_models.MetricReference("count", "v1")
    count = MetricValue("count", "v1", 0, None, 0, None, CapabilityState.AVAILABLE, ())
    row = report_models.DimensionRow(request().window, ("institution_id",), dimensions(), (count,))
    capability = report_models.ModuleCapability("summary", CapabilityState.AVAILABLE, (), ())
    module = report_models.ModuleView("summary", capability, (ref,), (row,))
    assert module.rows[0].metrics[0].value == 0
    with pytest.raises(SnapshotContractError):
        replace(
            module,
            capability=replace(
                capability, state=CapabilityState.UNAVAILABLE, reason_codes=("MISSING_EVIDENCE",)
            ),
        )
    with pytest.raises(SnapshotContractError):
        replace(module, metric_references=())
    with pytest.raises(SnapshotContractError):
        replace(
            row,
            group_by=("currency",),
            metrics=(
                MetricValue(
                    "amount",
                    "v1",
                    None,
                    None,
                    Decimal("1.00"),
                    "USD",
                    CapabilityState.AVAILABLE,
                    (),
                ),
            ),
        )


def test_dwd_results_refuse_duplicate_candidates_and_preserve_member_count() -> None:
    record = persisted_record()
    lineage = report_facts.FactLineage(
        selection().input_version_id,
        record.row_version_id,
        1,
        selection().run_id,
        selection().raw_sha256,
        record.transaction_time_utc,
        record.transaction_time_utc,
    )
    other = replace(
        lineage,
        input_version_id=selection(2).input_version_id,
        run_id=selection(2).run_id,
        raw_sha256=selection(2).raw_sha256,
        batch_id=2,
    )
    fact = report_facts.DwdFact(
        record, dimensions(), report_facts.TransactionKind.CONSUMPTION, None, (lineage, other)
    )
    assert report_facts.DwdResult((fact,), 1, 2, digest("dwd")).member_count == 2
    with pytest.raises(SnapshotContractError):
        report_facts.DwdResult((fact, fact), 2, 4, digest("dwd"))
    with pytest.raises(SnapshotContractError):
        report_facts.DwdResult((fact,), 1, 1, digest("dwd"))
    with pytest.raises(SnapshotContractError):
        replace(fact, record=replace(record, masked_card_group="1234567890123456*"))


def test_detail_pages_bind_scope_window_filters_and_cursor() -> None:
    record = persisted_record()
    query = report_models.DetailQuery(request().filters, None, 1)
    scope = report_models.AuthorizedReadScope(("000109",), True, "synthetic-actor")
    row = report_models.DetailRow(
        record.row_version_id,
        dimensions(),
        report_facts.TransactionKind.CONSUMPTION,
        None,
        record.amount,
        record.status,
    )
    page = report_models.DetailPage(digest("snapshot"), scope, query, (row,), row.fact_id)
    assert page.rows == (row,)
    with pytest.raises(SnapshotContractError):
        replace(page, rows=(row, row))
    with pytest.raises(SnapshotContractError):
        replace(page, query=replace(query, after_fact_id=row.fact_id))
    with pytest.raises(SnapshotContractError):
        replace(page, query=replace(query, filters=replace(query.filters, currencies=("USD",))))
    with pytest.raises(SnapshotContractError):
        replace(page, next_fact_id=digest("wrong-cursor"))


def test_frozen_content_is_bound_and_never_implies_publication() -> None:
    from cardbi.contracts.report_input import _canonical, _wire

    fixed, req = manifest(), request()
    model = report_models.ReportViewModel(
        snapshot_identity(fixed, req),
        fixed.manifest_sha256,
        fixed.cutoff_utc,
        req,
        report_models.CoverageResult((), False, False, False, ("MISSING_EVIDENCE",)),
        tuple(d for d in fixed.dependencies if d.kind.startswith("metric:")),
        fixed.dependencies,
        tuple(report_models.ChapterView(i, f"Synthetic chapter {i}", ()) for i in range(1, 9)),
        (),
    )
    identity = report_snapshot.BuildIdentity(
        model.snapshot_id,
        req.report_id,
        model.manifest_sha256,
        report_snapshot.request_sha256(req),
        1,
    )
    content = sha256(
        _canonical({"domain": "cardbi.report-content.v1", "model": _wire(model)})
    ).hexdigest()
    frozen = report_snapshot.FrozenSnapshot(identity, content, model)
    assert frozen.model.snapshot_id == identity.snapshot_id
    with pytest.raises(SnapshotContractError):
        replace(frozen, content_sha256=digest("tampered"))
    with pytest.raises(SnapshotContractError):
        replace(frozen, identity=replace(identity, manifest_sha256=digest("other")))
    with pytest.raises(SnapshotContractError):
        replace(frozen, identity=replace(identity, request_sha256=digest("other-request")))
    with pytest.raises(SnapshotContractError):
        report_snapshot.PublishedReport(frozen, CapabilityState.UNAVAILABLE, ("NOT_PUBLISHED",))
    unknown = report_snapshot.PublishedReport(None, CapabilityState.UNAVAILABLE, ("NOT_PUBLISHED",))
    assert unknown.snapshot is None


def test_card_group_page_never_enters_public_report_or_logs() -> None:
    from cardbi.contracts.report_input import _canonical, _wire

    cell = report_metrics.DwsCell(dimensions(), 0, 0, Decimal("0.00"), Decimal("0.00"))
    group = report_metrics.CardGroupCell("12**34", cell)
    snap_id = digest("snapshot")
    cursor = sha256(
        _canonical(
            {
                "domain": "cardbi.card-group-cursor.v1",
                "snapshot_id": snap_id,
                "masked_card_group": group.masked_card_group,
                "dimensions": _wire(cell.dimensions),
            }
        )
    ).hexdigest()
    query = report_models.DetailQuery(request().filters, None, 1)
    scope = report_models.AuthorizedReadScope(("000109",), True, "synthetic-actor")
    page = report_models.CardGroupPage(snap_id, scope, query, (group,), cursor)
    assert "12**34" not in repr(group) and "12**34" not in repr(page)
    with pytest.raises(SnapshotContractError):
        replace(page, next_fact_id=digest("other-cursor"))
    with pytest.raises(SnapshotContractError):
        replace(page, query=replace(query, after_fact_id=cursor))
    with pytest.raises(SnapshotContractError):
        replace(page, scope=replace(scope, detail_allowed=False))
    with pytest.raises(SnapshotContractError):
        report_models.DimensionRow(request().window, (), None, (group,))  # type: ignore[arg-type]
    with pytest.raises(SnapshotContractError):
        report_models.ModuleView(
            "groups",
            report_models.ModuleCapability("groups", CapabilityState.AVAILABLE, (), ()),
            (),
            (group,),
        )  # type: ignore[arg-type]


def test_safe_code_allowlist_and_doc_fields_are_explicit() -> None:
    doc = Path(__file__).parents[2] / "docs" / "contracts" / "report-snapshot-v1.md"
    text = doc.read_text(encoding="utf-8")
    assert all(code.value in text for code in report_input.SafeCode)
    assert "DEFERRED" in text and "cardbi.report-input.v1" in text
    assert "task7_ready_sha256" in text and "task9_handoff_sha256" in text
    with pytest.raises(SnapshotContractError):
        report_models.CoverageResult((), True, True, True, ())
    with pytest.raises(SnapshotContractError):
        report_models.CoverageCell(selection().batch_identity, None, CapabilityState.AVAILABLE, ())
    with pytest.raises(SnapshotContractError):
        MetricValue("rate", "v1", 0, 0, Decimal("0.00"), None, CapabilityState.AVAILABLE, ())
    unavailable = MetricValue(
        "rate", "v1", 0, 0, None, None, CapabilityState.UNAVAILABLE, ("ZERO_DENOMINATOR",)
    )
    assert unavailable.value is None
