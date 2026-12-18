"""Pure synthetic fixed inputs: no SQL fixture, source or publication authority."""

from dataclasses import fields, replace
from datetime import date
from decimal import Decimal
import importlib
from hashlib import sha256

import pytest

from cardbi.contracts.report_input import DateWindow, SnapshotContractError, CapabilityState
from cardbi.contracts.report_metrics import BucketDefinition
from cardbi.local_validation.dashboard.contracts import DashboardScope
from cardbi.metrics.buckets import bucket_dependency
from tests.helpers.local_validation import AUB, SWIFTPASS, WINDOW
from tests.unit.local_validation.test_report_builder import fixture, seal, encoded


def build(bundle=None, scope=None, **options):
    module = importlib.import_module("cardbi.local_validation.dashboard.dataset")
    return module.build_dataset(
        fixture()[0] if bundle is None else bundle,
        DashboardScope(WINDOW, None, (AUB, SWIFTPASS)) if scope is None else scope,
        "a" * 64,
        **options,
    )


def test_input_scope_not_filtered_report_rows():
    dataset = build()
    consumption = [c for c in dataset.cells if c.dimensions.transaction_type == "消费"]
    assert sum(c.success_count for c in consumption) == 5
    assert sum(c.failed_count for c in consumption) == 2
    assert sum(c.attempt_amount for c in consumption if c.dimensions.currency == "USD") == Decimal(
        "40.00"
    )
    assert sum(c.success_amount for c in consumption if c.dimensions.currency == "USD") == Decimal(
        "37.00"
    )
    assert sum(c.attempt_amount for c in consumption if c.dimensions.currency == "HKD") == Decimal(
        "17.00"
    )
    assert sum(c.success_amount for c in consumption if c.dimensions.currency == "HKD") == Decimal(
        "12.00"
    )
    returned = [c for c in dataset.cells if c.dimensions.transaction_type == "退货"]
    assert [(c.success_count, c.attempt_amount) for c in returned] == [(1, Decimal("99.00"))]
    assert dataset.amount_distribution_state is CapabilityState.UNAVAILABLE
    assert all(c.bucket_label == "unavailable" for c in dataset.cells)
    assert dataset.cell_count == len(dataset.cells)
    dataset.revalidate()


def test_deterministic_digest_across_input_and_row_order():
    bundle = fixture()[0]
    reordered = replace(
        bundle, rows=tuple(reversed(bundle.rows)), evidence=tuple(reversed(bundle.evidence))
    )
    assert build(bundle).dataset_sha256 == build(reordered).dataset_sha256


@pytest.mark.parametrize("empty", [False, True])
def test_31_day_offline_build_has_no_source(empty):
    bundle = fixture(days=tuple(range(1, 32)), empty=empty)[0]
    scope = DashboardScope(
        DateWindow(date(2026, 10, 1), date(2026, 10, 31)), None, (AUB, SWIFTPASS)
    )
    result = build(bundle, scope)
    assert len(result.evidence) == 62
    assert len(result.members) == (0 if empty else 8)
    assert sum(c.success_count + c.failed_count for c in result.cells) == (0 if empty else 8)
    result.revalidate()


def test_bucket_boundaries_from_fixed_facts():
    bundle = fixture()[0]
    rows = list(bundle.rows)
    for index, amount in ((0, "99.99"), (1, "100.00")):
        rows[index] = replace(
            rows[index], record=replace(rows[index].record, amount=Decimal(amount))
        )
    definition = BucketDefinition(
        "USD", "synthetic-v1", (Decimal("0.00"), Decimal("100.00")), "b" * 64
    )
    bundle = replace(
        bundle,
        rows=tuple(rows),
        manifest=seal(
            replace(
                bundle.manifest,
                dependencies=bundle.manifest.dependencies + (bucket_dependency(definition),),
            )
        ),
    )
    result = build(bundle, bucket_definitions=(definition,))
    cells = [
        c
        for c in result.cells
        if c.dimensions.merchant_id == "0003/branch"
        and c.dimensions.institution_id == AUB
        and c.dimensions.currency == "USD"
    ]
    assert {(c.bucket_label, c.attempt_amount, c.success_count, c.failed_count) for c in cells} == {
        ("[0.00,100.00)", Decimal("99.99"), 1, 0),
        ("[100.00,+inf)", Decimal("100.00"), 0, 1),
    }
    assert cells[0].dimensions == cells[1].dimensions
    assert cells[0].cell_id != cells[1].cell_id
    assert result.amount_distribution_state is CapabilityState.DEGRADED
    with pytest.raises(SnapshotContractError):
        build(fixture()[0], bucket_definitions=(definition,))


@pytest.mark.parametrize(
    "change", ["hash", "count", "incomplete", "conflict", "quarantine", "duplicate", "date"]
)
def test_invalid_evidence_and_members_reject(change):
    bundle = fixture()[0]
    with pytest.raises(SnapshotContractError):
        evidence = bundle.evidence[0]
        if change == "hash":
            evidence = replace(evidence, member_sha256="c" * 64)
        elif change == "count":
            evidence = replace(evidence, accepted_count=evidence.accepted_count + 1)
        elif change == "incomplete":
            evidence = replace(evidence, complete=False)
        elif change in ("conflict", "quarantine"):
            evidence = replace(
                evidence,
                duplicate_count=1,
                **{change + ("_count" if change == "conflict" else "d_count"): 1},
            )
        elif change == "duplicate":
            bundle = replace(bundle, evidence=(evidence,) + bundle.evidence)
        else:
            row = bundle.rows[0]
            bundle = replace(
                bundle,
                rows=(
                    replace(
                        row,
                        record=replace(row.record, transaction_time_source_text="2026/10/16 12:34"),
                    ),
                )
                + bundle.rows[1:],
            )
        if change not in ("duplicate", "date"):
            bundle = replace(bundle, evidence=(evidence,) + bundle.evidence[1:])
        build(bundle)


def test_missing_scope_and_comparison_are_not_zero():
    for scope in (
        DashboardScope(DateWindow(date(2026, 10, 16), date(2026, 10, 18)), None, (AUB, SWIFTPASS)),
        DashboardScope(
            WINDOW, DateWindow(date(2026, 10, 15), date(2026, 10, 16)), (AUB, SWIFTPASS)
        ),
    ):
        with pytest.raises(SnapshotContractError):
            build(scope=scope)


@pytest.mark.parametrize(
    "field,value", [("snapshot_id", "bad"), ("dataset_sha256", "0" * 64), ("cell_count", 999)]
)
def test_dataset_constructor_rejects_tampering(field, value):
    with pytest.raises(SnapshotContractError):
        replace(build(), **{field: value})


def test_revalidate_detects_cell_mutation_and_duplicate_ids():
    dataset = build()
    with pytest.raises(SnapshotContractError):
        replace(dataset, cells=dataset.cells + (dataset.cells[0],))
    object.__setattr__(dataset.cells[0], "success_count", 999)
    with pytest.raises(SnapshotContractError):
        dataset.revalidate()


@pytest.mark.parametrize(
    "field,value",
    [
        ("success_count", -1),
        ("failed_count", True),
        ("attempt_amount", Decimal("-1.00")),
        ("success_amount", Decimal("1.001")),
        ("success_count", 2**64),
    ],
)
def test_cell_rejects_invalid_statistics(field, value):
    with pytest.raises(SnapshotContractError):
        replace(build().cells[0], **{field: value})


def test_complete_comparison_and_exact_identifiers_are_retained():
    bundle = fixture(days=(15, 16, 17, 18))[0]
    row = bundle.rows[0]
    bundle = replace(
        bundle,
        rows=(
            replace(
                row,
                record=replace(
                    row.record,
                    merchant_id="0003/分店",
                    payment_channel_id="0001",
                    transaction_type="未知/类型",
                ),
            ),
        )
        + bundle.rows[1:],
    )
    scope = DashboardScope(
        WINDOW, DateWindow(date(2026, 10, 15), date(2026, 10, 16)), (AUB, SWIFTPASS)
    )
    dataset = build(bundle, scope)
    unknown = [c for c in dataset.cells if c.dimensions.transaction_type == "未知/类型"]
    assert [
        (c.dimensions.merchant_id, c.dimensions.payment_channel_id, c.success_count)
        for c in unknown
    ] == [("0003/分店", "0001", 1)]
    assert len(dataset.evidence) == 8


@pytest.mark.parametrize(
    "change", ["scope", "evidence", "member", "dependency", "cutoff", "cells", "input_id"]
)
def test_digest_and_structural_binding_reject_nested_tampering(change):
    dataset = build()
    if change == "scope":
        object.__setattr__(
            dataset.scope, "comparison_window", DateWindow(date(2026, 10, 15), date(2026, 10, 16))
        )
    elif change == "evidence":
        object.__setattr__(dataset.evidence[0], "complete", False)
    elif change == "member":
        object.__setattr__(dataset.members[0], "row_version_id", "f" * 64)
    elif change == "dependency":
        object.__setattr__(dataset.manifest.dependencies[0], "sha256", "f" * 64)
    elif change == "cutoff":
        object.__setattr__(
            dataset.manifest, "cutoff_utc", dataset.manifest.cutoff_utc.replace(hour=1)
        )
    elif change == "input_id":
        object.__setattr__(
            dataset.manifest.inputs[0],
            "input_version_id",
            dataset.manifest.inputs[1].input_version_id,
        )
    else:
        object.__setattr__(dataset, "cells", ())
    with pytest.raises(SnapshotContractError):
        dataset.revalidate()


@pytest.mark.parametrize("approved", [False, True])
def test_all_currencies_require_manifest_bound_nonzero_bucket_receipts(approved):
    bundle = fixture()[0]
    definitions = tuple(
        BucketDefinition(currency, "synthetic-v1", (Decimal("0.00"), Decimal("100.00")), "d" * 64)
        for currency in ("HKD", "USD")
    )
    bundle = replace(
        bundle,
        manifest=seal(
            replace(
                bundle.manifest,
                dependencies=bundle.manifest.dependencies
                + tuple(bucket_dependency(d) for d in definitions),
            )
        ),
    )
    if not approved:
        definitions = (replace(definitions[0], approval_sha256="0" * 64), definitions[1])
        with pytest.raises(SnapshotContractError):
            build(bundle, bucket_definitions=definitions)
    else:
        dataset = build(bundle, bucket_definitions=definitions)
        assert dataset.amount_distribution_state is CapabilityState.AVAILABLE
        assert sum(
            c.attempt_amount for c in dataset.cells if c.dimensions.currency == "USD"
        ) == Decimal("139.00")


def test_synthetic_mode_is_not_a_local_qualification_bypass():
    from cardbi.contracts.report_input import BuildMode

    bundle = fixture()[0]
    bundle = replace(
        bundle,
        manifest=seal(
            replace(
                bundle.manifest, mode=BuildMode.SYNTHETIC, contract_version="cardbi.report-input.v1"
            )
        ),
    )
    with pytest.raises(SnapshotContractError):
        build(bundle)


def test_all_twenty_merchants_survive_preview_and_topn_limits():
    bundle = fixture()[0]
    chosen = bundle.manifest.inputs[0]
    base = next(row for row in bundle.rows if row.selection == chosen)
    records = []
    for index in range(20):
        key = sha256(f"synthetic-key-{index}".encode()).hexdigest()
        content = sha256(f"synthetic-content-{index}".encode()).hexdigest()
        framed = sha256()
        for part in ("cardbi.card-order2.row-version.v1", key, content):
            data = part.encode()
            framed.update(len(data).to_bytes(8, "big"))
            framed.update(data)
        records.append(
            replace(
                base.record,
                row_number=index + 1,
                candidate_key_digest=key,
                canonical_digest=content,
                row_version_id=framed.hexdigest(),
                merchant_id=f"000{index}/商户",
                amount=Decimal("1.01"),
                transaction_type="消费",
            )
        )
    chosen = replace(
        chosen,
        accepted_content_sha256=sha256(
            encoded(sorted(r.canonical_digest for r in records))
        ).hexdigest(),
    )
    evidence = next(
        e for e in bundle.evidence if e.selection.input_version_id == chosen.input_version_id
    )
    evidence = replace(
        evidence,
        selection=chosen,
        raw_count=20,
        parsed_count=20,
        accepted_count=20,
        duplicate_count=0,
        member_sha256=sha256(
            encoded(
                {
                    "domain": "cardbi.report-members.v1",
                    "input_version_id": chosen.input_version_id,
                    "row_version_ids": sorted(r.row_version_id for r in records),
                }
            )
        ).hexdigest(),
    )
    bundle = replace(
        bundle,
        manifest=seal(replace(bundle.manifest, inputs=(chosen,))),
        evidence=(evidence,),
        rows=tuple(replace(base, record=r, selection=chosen) for r in records),
    )
    scope = DashboardScope(
        DateWindow(chosen.batch_identity.business_date, chosen.batch_identity.business_date),
        None,
        (chosen.batch_identity.institution_id,),
    )
    dataset = build(bundle, scope)
    assert dataset.cell_count == 20
    assert len({c.dimensions.merchant_id for c in dataset.cells}) == 20
    assert sum(c.success_count for c in dataset.cells) == 20
    assert sum(c.attempt_amount for c in dataset.cells) == Decimal("20.20")


@pytest.mark.parametrize("target", ["cell_dimensions", "scope", "manifest"])
def test_malformed_nested_contracts_raise_safe_errors(target):
    dataset = build()
    with pytest.raises(SnapshotContractError):
        if target == "cell_dimensions":
            replace(dataset.cells[0], dimensions=42)
        else:
            replace(dataset, **{target: 42})


def assert_resealed_rejects(dataset, changes, entry):
    """Public checksums are intentionally recomputed: test structural checks."""
    from cardbi.local_validation.dashboard.dataset_contracts import content_digest

    payload = tuple(
        (f.name, changes.get(f.name, getattr(dataset, f.name)))
        for f in fields(dataset)
        if f.name != "dataset_sha256"
    )
    changes = dict(changes, dataset_sha256=content_digest(dataset.version, payload))
    with pytest.raises(SnapshotContractError, match="RECONCILIATION_FAILED|DUPLICATE_INPUT"):
        if entry == "constructor":
            replace(dataset, **changes)
        else:
            for name, value in changes.items():
                object.__setattr__(dataset, name, value)
            dataset.revalidate()


@pytest.mark.parametrize("entry", ["constructor", "revalidate"])
@pytest.mark.parametrize(
    "change", ["missing_all", "missing_one", "inflated", "shifted_unit", "duplicated"]
)
def test_resealed_cell_population_must_match_verified_members(entry, change):
    dataset = build()
    cells = dataset.cells
    if change == "missing_all":
        cells = ()
    elif change == "missing_one":
        cells = cells[1:]
    elif change == "inflated":
        cells = (replace(cells[0], success_count=cells[0].success_count + 1),) + cells[1:]
    elif change == "duplicated":
        cells = tuple(sorted(cells + (cells[0],), key=lambda c: c.cell_id))
    else:
        # Keep the global total at eight but move a member between units.
        donor = next(c for c in cells if c.success_count and c.dimensions.institution_id == AUB)
        recipient = next(c for c in cells if c.dimensions.institution_id == SWIFTPASS)
        cells = tuple(
            replace(c, success_count=c.success_count - 1)
            if c is donor
            else replace(c, success_count=c.success_count + 1)
            if c is recipient
            else c
            for c in cells
        )
    assert_resealed_rejects(dataset, {"cells": cells, "cell_count": len(cells)}, entry)


@pytest.mark.parametrize("entry", ["constructor", "revalidate"])
def test_resealed_zero_evidence_cannot_have_positive_cells(entry):
    dataset = build(fixture(empty=True)[0])
    cell = build().cells[0]
    assert_resealed_rejects(dataset, {"cells": (cell,), "cell_count": 1}, entry)


@pytest.mark.parametrize("entry", ["constructor", "revalidate"])
@pytest.mark.parametrize(
    "target", ["inputs", "dependencies", "institutions", "duplicate_institution"]
)
def test_nested_mutation_is_rejected_without_silent_normalization(entry, target):
    dataset = build()
    if target in ("inputs", "dependencies"):
        nested = dataset.manifest
        name = target
        value = tuple(reversed(getattr(nested, name)))
    else:
        nested = dataset.scope
        name = "institution_ids"
        value = (
            tuple(reversed(nested.institution_ids))
            if target == "institutions"
            else nested.institution_ids + (nested.institution_ids[0],)
        )
    object.__setattr__(nested, name, value)
    try:
        with pytest.raises(SnapshotContractError):
            if entry == "constructor":
                replace(dataset)
            else:
                dataset.revalidate()
    finally:
        assert getattr(nested, name) == value


def test_initial_nested_canonicalization_preserves_order_independent_digest():
    bundle = fixture()[0]
    scope = DashboardScope(WINDOW, None, (SWIFTPASS, AUB, SWIFTPASS))
    manifest = seal(
        replace(
            bundle.manifest,
            inputs=tuple(reversed(bundle.manifest.inputs)),
            dependencies=tuple(reversed(bundle.manifest.dependencies)),
        )
    )
    reordered = replace(
        bundle,
        manifest=manifest,
        evidence=tuple(reversed(bundle.evidence)),
        rows=tuple(reversed(bundle.rows)),
    )
    assert build(reordered, scope).dataset_sha256 == build(bundle).dataset_sha256


def test_population_reconciliation_includes_nonconsumption_without_changing_metrics():
    dataset = build()
    # The fixture has eight verified members: seven consumption plus one return.
    assert sum(c.success_count + c.failed_count for c in dataset.cells) == 8
    assert (
        sum(
            c.success_count + c.failed_count
            for c in dataset.cells
            if c.dimensions.transaction_type == "消费"
        )
        == 7
    )
    assert (
        sum(
            c.success_count + c.failed_count
            for c in dataset.cells
            if c.dimensions.transaction_type == "退货"
        )
        == 1
    )
    dataset.revalidate()
