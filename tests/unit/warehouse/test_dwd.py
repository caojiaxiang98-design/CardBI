"""DWD semantics from synthetic immutable members; execution deferred."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json

import pytest

from cardbi.contracts.report_input import (
    BuildMode,
    SourceTimeState,
    SnapshotContractError,
    canonical_manifest,
)
from cardbi.contracts.report_facts import TransactionKind
from tests.helpers.report_snapshots import selection
from tests.unit.warehouse.test_inputs import bundle, record
from cardbi.warehouse.dwd import build_dwd


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("消费", TransactionKind.CONSUMPTION),
        ("退货", TransactionKind.RETURN),
        ("退款", TransactionKind.REFUND),
        ("预授权", TransactionKind.PREAUTHORIZATION),
        ("new source enum", TransactionKind.UNKNOWN),
        ("consumption", TransactionKind.UNKNOWN),
    ),
)
def test_transaction_kind_keeps_raw_label_and_maps_only_approved_values(raw, expected):
    result = build_dwd(bundle(((selection(), (record(transaction_type=raw),)),)))
    assert result.facts[0].kind is expected
    assert result.facts[0].record.transaction_type == raw
    assert result.facts[0].dimensions.transaction_type == raw


def test_lossless_ids_money_and_source_fields_are_retained():
    result = build_dwd(bundle(((selection(), (record(merchant_id="00007"),)),)))
    fact = result.facts[0]
    assert fact.dimensions.payment_channel_id == "1017"
    assert fact.dimensions.owning_channel_id == "00042"
    assert fact.dimensions.payment_type_id == "00066"
    assert fact.dimensions.merchant_id == "00007"
    assert fact.record.payment_channel_id == "1,017.00"
    assert fact.record.bin6 == "004321"
    assert fact.dimensions.three_ds_tag == "non 3DS"
    assert fact.dimensions.response_code == "00"
    assert fact.record.amount == Decimal("0.00")
    assert isinstance(fact.record.amount, Decimal)


def test_large_decimal_is_not_rounded_during_transform_or_hashing():
    amount = Decimal("1234567890123456789012345678901234567890.12")
    fact = build_dwd(
        bundle(
            (
                (
                    selection(),
                    (
                        record(
                            amount=amount,
                            amount_text="1234567890123456789012345678901234567890.12",
                        ),
                    ),
                ),
            )
        )
    ).facts[0]
    assert fact.record.amount == amount
    assert fact.record.amount.as_tuple().exponent == -2


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("0007", "0007"),
        ("001,017.00", "001017"),
        ("0007.00", "0007"),
        ("1.03E+11", "1.03E+11"),
        ("1000**66", "1000**66"),
        ("1,017.01", "1,017.01"),
        ("AbC", "AbC"),
        ("abc", "abc"),
        ("", "unknown"),
    ),
)
def test_identifier_normalization_does_not_guess_or_fold(raw, expected):
    fact = build_dwd(bundle(((selection(), (record(payment_type_id=raw),)),))).facts[0]
    assert fact.dimensions.payment_type_id == expected
    assert fact.record.payment_type_id == raw


def test_blank_mids_matching_names_and_masked_collisions_do_not_merge_facts():
    result = build_dwd(bundle(((selection(), (record("a"), record("b"))),)))
    assert result.unique_fact_count == 2
    assert all(fact.dimensions.merchant_id == "unknown" for fact in result.facts)
    assert len({fact.record.masked_card_group for fact in result.facts}) == 1
    assert len({fact.record.candidate_key_digest for fact in result.facts}) == 2
    assert not hasattr(result, "unique_card_count")


def test_same_mid_is_scoped_by_institution_and_case_is_preserved():
    other = selection(1, "000110")
    second = record(
        "second",
        institution_id="000110",
        first_observed_run_id=other.run_id,
        raw_sha256=other.raw_sha256,
        merchant_id="AbC",
    )
    result = build_dwd(
        bundle(
            (
                (selection(), (record(merchant_id="AbC"), record("case", merchant_id="abc"))),
                (other, (second,)),
            )
        )
    )
    assert {(f.dimensions.institution_id, f.dimensions.merchant_id) for f in result.facts} == {
        ("000109", "AbC"),
        ("000109", "abc"),
        ("000110", "AbC"),
    }


def test_unconfirmed_source_time_never_promotes_parser_default_utc():
    fact = build_dwd(bundle()).facts[0]
    assert fact.confirmed_event_utc is None
    assert fact.dimensions.source_hour == 8
    assert fact.dimensions.business_date.isoformat() == "2020-01-01"
    assert fact.record.transaction_time_utc == datetime(2020, 1, 1, 0, 46, tzinfo=UTC)


def confirmed_bundle(time_text: str, zone: str):
    fixed = bundle(((selection(), (record(transaction_time_source_text=time_text),)),))
    chosen = replace(
        fixed.manifest,
        mode=BuildMode.QUALIFIED,
        qualification_id="synthetic-receipt",
        source_time_state=SourceTimeState.CONFIRMED,
        confirmed_source_timezone=zone,
    )
    chosen = replace(chosen, manifest_sha256=hashlib.sha256(canonical_manifest(chosen)).hexdigest())
    return replace(fixed, manifest=chosen)


def test_confirmed_event_uses_explicit_zone_and_source_text():
    fact = build_dwd(confirmed_bundle("2020/1/1 08:46", "UTC")).facts[0]
    assert fact.confirmed_event_utc == datetime(2020, 1, 1, 8, 46, tzinfo=UTC)


@pytest.mark.parametrize("text", ("2020/3/8 02:30", "2020/11/1 01:30"))
def test_ambiguous_or_nonexistent_source_time_fails_closed(text):
    with pytest.raises(SnapshotContractError, match="INVALID_TIME"):
        build_dwd(confirmed_bundle(text, "America/New_York"))


def test_same_version_multiple_members_preserves_lineage():
    first = record()
    result = build_dwd(bundle(((selection(1), (first,)), (selection(2), (first,)))))
    assert (result.unique_fact_count, result.member_count) == (1, 2)
    fact = result.facts[0]
    assert {link.input_version_id for link in fact.lineage} == {
        selection(1).input_version_id,
        selection(2).input_version_id,
    }
    assert all(
        link.run_id == first.first_observed_run_id
        and link.raw_sha256 == first.raw_sha256
        and link.batch_id == 1
        for link in fact.lineage
    )


def test_dwd_digest_is_canonical_and_order_independent():
    first, second = record("a"), record("b")
    forward = build_dwd(bundle(((selection(), (first, second)),)))
    reverse = build_dwd(bundle(((selection(), (second, first)),)))
    assert forward == reverse
    from cardbi.contracts.report_input import _wire

    payload = _wire(forward)
    del payload["facts_sha256"]
    expected = hashlib.sha256(
        json.dumps(
            {"domain": "cardbi.report-dwd.v1", "result": payload},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()
    assert forward.facts_sha256 == expected


def test_successful_zero_row_build_has_real_empty_result():
    result = build_dwd(bundle(((selection(), ()),)))
    assert result.facts == ()
    assert result.unique_fact_count == result.member_count == 0


def test_empty_transaction_type_fails_closed_instead_of_becoming_consumption():
    # Frozen S0 requires nonempty dimensions equal to the untouched raw label.
    with pytest.raises(SnapshotContractError, match="UNKNOWN_DIMENSION"):
        build_dwd(bundle(((selection(), (record(transaction_type=""),)),)))
