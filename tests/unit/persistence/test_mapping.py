"""Tests for mapping verified Round 1A records into safe persistence commands."""

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.deduplication import RowClassification, classify_rows
from cardbi.ingestion.card_order2.input_version import build_input_version_candidate
from cardbi.ingestion.card_order2.models import (
    CardOrder2Record,
    RowIssue,
    RowIssueCode,
    TimePrecision,
    TransactionStatus,
)
from cardbi.ingestion.card_order2.pipeline import CardOrder2IngestionResult
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMN_INDEX, CARD_ORDER2_COLUMNS
from cardbi.ingestion.raw_verifier import VerifiedRawPackage
from cardbi.persistence.mapping import (
    InputCommitAttemptMetadata,
    RowMappingContractError,
    build_input_commit_command,
)


BATCH = BatchIdentity("source-synthetic", "institution-synthetic", date(2026, 9, 23))
SENSITIVE_APPROVAL_VALUE = "secret-" + "auth"


def _values(**updates: str) -> tuple[str, ...]:
    values = [f"synthetic-{index}" for index in range(len(CARD_ORDER2_COLUMNS))]
    defaults = {
        "交易时间": "2026/9/23 8:30",
        "系统流水号": "synthetic-trace",
        "系统参考号": "secret-reference",
        "第三方订单号": "secret-order",
        "机构编号": BATCH.institution_id,
        "机构名称": "合成机构",
        "支付通道id": "channel-001",
        "支付通道名称": "通道甲",
        "支付类型id": "card",
        "支付类型名称": "卡支付",
        "所属渠道id": "owner-001",
        "所属渠道": "所属通道",
        "商户号": "merchant-001",
        "商户名称": "synthetic-merchant",
        "交易类型": "消费",
        "卡类型": "credit",
        "商户币种": "PHP",
        "交易金额": "123.45",
        "交易状态": "成功",
        "授权码": SENSITIVE_APPROVAL_VALUE,
        "卡号前六位": "411111",
        "卡号": "411111******1111",
        "金额区间": "100-200",
        "3DS费用": "0",
        "3DS交易标签": "on 3DS",
        "支付通道响应码": "00",
        "响应信息描述": "approved",
        "风控响应码": "R0",
        "风控响应描述信息": "safe",
    }
    defaults.update(updates)
    for key, value in defaults.items():
        values[CARD_ORDER2_COLUMN_INDEX[key]] = value
    return tuple(values)


def _record(row_number: int, **updates: str) -> CardOrder2Record:
    values = _values(**updates)
    return CardOrder2Record(
        row_number=row_number,
        raw_values=values,
        transaction_time_text=values[CARD_ORDER2_COLUMN_INDEX["交易时间"]],
        transaction_time_utc=datetime(2026, 9, 23, 0, 30, tzinfo=timezone.utc),
        time_precision=TimePrecision.MINUTE,
        system_trace_no=values[CARD_ORDER2_COLUMN_INDEX["系统流水号"]],
        institution_id=BATCH.institution_id,
        currency=values[CARD_ORDER2_COLUMN_INDEX["商户币种"]],
        amount_text=values[CARD_ORDER2_COLUMN_INDEX["交易金额"]],
        amount=Decimal(values[CARD_ORDER2_COLUMN_INDEX["交易金额"]]),
        status=TransactionStatus(values[CARD_ORDER2_COLUMN_INDEX["交易状态"]]),
        three_ds_fee_text=values[CARD_ORDER2_COLUMN_INDEX["3DS费用"]],
        three_ds_fee=Decimal(values[CARD_ORDER2_COLUMN_INDEX["3DS费用"]]),
        canonical_digest="a" * 64,
    )


def _package(rows: int) -> VerifiedRawPackage:
    manifest = SimpleNamespace(
        batch_identity=BATCH,
        run_id="run-synthetic",
        raw_row_count=rows,
        started_at=datetime(2026, 9, 23, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 23, 0, 1, tzinfo=timezone.utc),
    )
    return cast(
        VerifiedRawPackage,
        cast(
            Any,
            SimpleNamespace(
                manifest=manifest,
                actual_bytes=123,
                actual_sha256="b" * 64,
                parsed_row_count=rows,
            ),
        ),
    )


def _metadata() -> InputCommitAttemptMetadata:
    return InputCommitAttemptMetadata(
        attempt_number=1,
        started_at=datetime(2026, 9, 23, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 23, 0, 2, tzinfo=timezone.utc),
        source_alias="source",
        institution_alias="institution",
    )


def _result(
    *rows: CardOrder2Record | RowIssue,
) -> tuple[
    CardOrder2IngestionResult, VerifiedRawPackage, dict[str, int], InputCommitAttemptMetadata
]:
    package = _package(len(rows))
    classification = classify_rows(BATCH, tuple(rows))
    candidate = (
        build_input_version_candidate(package, classification)
        if classification.is_committable
        else None
    )
    return (
        CardOrder2IngestionResult(BATCH, cast(Any, SimpleNamespace()), classification, candidate),
        package,
        dict(CARD_ORDER2_COLUMN_INDEX),
        _metadata(),
    )


def test_mapping_excludes_sensitive_source_fields() -> None:
    command = build_input_commit_command(*_result(_record(2, **{"系统流水号": "secret-trace"})))
    serialized = repr(command)
    for value in (
        "secret-trace",
        SENSITIVE_APPROVAL_VALUE,
        "secret-order",
        "411111******1111",
    ):
        assert value not in serialized
    assert not hasattr(command.accepted_versions[0], "authorization_code")


def test_conflict_and_quarantine_become_safe_findings() -> None:
    conflict_a = _record(2, **{"系统流水号": "conflict", "商户名称": "one"})
    conflict_b = replace(
        _record(3, **{"系统流水号": "conflict", "商户名称": "two"}), canonical_digest="b" * 64
    )
    command = build_input_commit_command(
        *_result(conflict_a, conflict_b, RowIssue(4, RowIssueCode.INVALID_MONEY))
    )
    assert command.candidate is None
    assert len(command.conflict_versions) == 2
    assert {finding.classification.value for finding in command.findings} == {
        "conflict",
        "quarantined",
    }


def test_rejected_mixed_batch_preserves_accepted_evidence_and_truthful_counts() -> None:
    accepted = _record(2, **{"系统流水号": "accepted-trace"})
    conflict_a = _record(3, **{"系统流水号": "conflict-trace", "商户名称": "one"})
    conflict_b = replace(
        _record(4, **{"系统流水号": "conflict-trace", "商户名称": "two"}),
        canonical_digest="b" * 64,
    )

    command = build_input_commit_command(
        *_result(accepted, conflict_a, conflict_b, RowIssue(5, RowIssueCode.INVALID_MONEY))
    )

    assert command.candidate is None
    assert [version.canonical_digest for version in command.accepted_versions] == ["a" * 64]
    assert command.raw_count == 4
    assert command.parsed_count == 4
    assert command.accepted_count == 1
    assert command.duplicate_count == 0
    assert command.conflict_count == 2
    assert command.quarantined_count == 1
    assert "raw_count=4" in repr(command)
    assert "parsed_count=4" in repr(command)
    assert "accepted_count=1" in repr(command)
    assert "duplicate_count=0" in repr(command)
    assert "conflict_count=2" in repr(command)
    assert "quarantined_count=1" in repr(command)


def test_every_in_batch_conflict_has_a_typed_persistable_version() -> None:
    first = _record(2, **{"系统流水号": "synthetic-sensitive-trace"})
    second = replace(
        _record(3, **{"系统流水号": "synthetic-sensitive-trace"}), canonical_digest="b" * 64
    )
    command = build_input_commit_command(*_result(first, second))
    assert len(command.conflict_versions) == 2
    assert {item.canonical_digest for item in command.conflict_versions} == {"a" * 64, "b" * 64}
    assert "synthetic-sensitive-trace" not in repr(command)


def test_mapping_preserves_approved_values_without_source_repr_leakage() -> None:
    long_value = "秘密" + "x" * 100_000
    command = build_input_commit_command(
        *_result(
            _record(
                2,
                **{
                    "系统流水号": long_value,
                    "第三方订单号": long_value,
                    "商户名称": long_value,
                    "商户币种": "USD",
                    "交易金额": "999.99",
                },
            ),
            _record(3, **{"系统流水号": "other", "商户币种": "PHP"}),
        )
    )
    assert {version.currency for version in command.accepted_versions} == {"USD", "PHP"}
    usd = next(version for version in command.accepted_versions if version.currency == "USD")
    assert usd.amount == Decimal("999.99")
    assert usd.transaction_time_utc == datetime(2026, 9, 23, 0, 30, tzinfo=timezone.utc)
    assert long_value not in repr(command)
    assert len(repr(command)) < 300


def test_zero_row_and_duplicate_only_batches_are_committable_and_immutable() -> None:
    zero = build_input_commit_command(*_result())
    duplicate = build_input_commit_command(*_result(_record(2), _record(3)))
    assert zero.candidate is not None
    assert zero.accepted_versions == ()
    assert len(duplicate.accepted_versions) == 1
    assert [finding.classification.value for finding in duplicate.findings] == ["duplicate"]
    with pytest.raises(FrozenInstanceError):
        duplicate.accepted_versions = ()  # type: ignore[misc]


def test_digests_are_deterministic_and_bind_the_candidate_key() -> None:
    first = build_input_commit_command(*_result(_record(2, **{"系统流水号": "same-trace"})))
    repeat = build_input_commit_command(*_result(_record(2, **{"系统流水号": "same-trace"})))
    changed = build_input_commit_command(*_result(_record(2, **{"系统流水号": "other-trace"})))
    assert first.accepted_versions[0].candidate_key_digest == (
        repeat.accepted_versions[0].candidate_key_digest
    )
    assert first.accepted_versions[0].row_version_id == repeat.accepted_versions[0].row_version_id
    assert first.accepted_versions[0].candidate_key_digest != (
        changed.accepted_versions[0].candidate_key_digest
    )
    assert first.accepted_versions[0].row_version_id != changed.accepted_versions[0].row_version_id


def test_record_institution_drift_from_the_batch_fails_closed() -> None:
    forged = replace(_record(2), institution_id="other-institution")
    result, package, column_index, metadata = _result(forged)
    with pytest.raises(RowMappingContractError, match="mapping.invalid_record_institution"):
        build_input_commit_command(result, package, column_index, metadata)


@pytest.mark.parametrize(
    ("name", "records", "classified"),
    [
        (
            "accepted row with a null digest",
            lambda classification: classification.parsed_records,
            lambda classification: replace(classification.rows[0], canonical_digest=None),
        ),
        (
            "accepted row without a parsed record",
            lambda classification: (),
            lambda classification: classification.rows[0],
        ),
        (
            "duplicate row with a null digest",
            lambda classification: classification.parsed_records,
            lambda classification: replace(classification.rows[1], canonical_digest=None),
        ),
        (
            "conflict row without a parsed record",
            lambda classification: classification.parsed_records[:1],
            lambda classification: classification.rows[1],
        ),
    ],
)
def test_non_quarantined_rows_require_exactly_one_matching_record(
    name: str,
    records: Any,
    classified: Any,
) -> None:
    source = (
        _result(_record(2), _record(3))
        if "duplicate" in name
        else _result(
            _record(2, **{"系统流水号": "conflict", "商户名称": "one"}),
            replace(
                _record(3, **{"系统流水号": "conflict", "商户名称": "two"}),
                canonical_digest="b" * 64,
            ),
        )
        if "conflict" in name
        else _result(_record(2))
    )
    result, package, column_index, metadata = source
    classification = result.classification
    changed = replace(
        result,
        classification=replace(
            classification,
            parsed_records=records(classification),
            rows=(classified(classification), *classification.rows[1:]),
        ),
    )

    with pytest.raises(RowMappingContractError, match="mapping."):
        build_input_commit_command(changed, package, column_index, metadata)


def test_accepted_row_cannot_omit_both_its_record_and_digest() -> None:
    result, package, column_index, metadata = _result(_record(2))
    changed = replace(
        result,
        classification=replace(
            result.classification,
            parsed_records=(),
            rows=(replace(result.classification.rows[0], canonical_digest=None),),
        ),
    )

    with pytest.raises(RowMappingContractError, match="mapping.missing_row_association"):
        build_input_commit_command(changed, package, column_index, metadata)


def test_duplicate_row_cannot_omit_both_its_record_and_digest() -> None:
    result, package, column_index, metadata = _result(_record(2), _record(3))
    changed = replace(
        result,
        classification=replace(
            result.classification,
            parsed_records=result.classification.parsed_records[:1],
            rows=(
                result.classification.rows[0],
                replace(result.classification.rows[1], canonical_digest=None),
            ),
        ),
    )

    with pytest.raises(RowMappingContractError, match="mapping.missing_row_association"):
        build_input_commit_command(changed, package, column_index, metadata)


@pytest.mark.parametrize(
    "row",
    [
        replace(
            _result(RowIssue(2, RowIssueCode.INVALID_MONEY))[0].classification.rows[0],
            canonical_digest="a" * 64,
        ),
        replace(
            _result(_record(2))[0].classification.rows[0],
            classification=RowClassification.QUARANTINED,
            canonical_digest=None,
        ),
    ],
)
def test_quarantined_rows_require_no_record_and_a_null_digest(row: Any) -> None:
    if row.canonical_digest is None:
        result, package, column_index, metadata = _result(_record(2))
    else:
        result, package, column_index, metadata = _result(RowIssue(2, RowIssueCode.INVALID_MONEY))
    changed = replace(result, classification=replace(result.classification, rows=(row,)))

    with pytest.raises(RowMappingContractError, match="mapping."):
        build_input_commit_command(changed, package, column_index, metadata)


def test_mapping_rejects_coordinated_classified_and_parsed_digest_drift() -> None:
    result, package, column_index, metadata = _result(_record(2))
    drifted_record = replace(result.classification.parsed_records[0], canonical_digest="c" * 64)
    drifted_row = replace(result.classification.rows[0], canonical_digest="c" * 64)
    changed = replace(
        result,
        classification=replace(
            result.classification,
            parsed_records=(drifted_record,),
            rows=(drifted_row,),
        ),
    )

    with pytest.raises(RowMappingContractError, match="mapping."):
        build_input_commit_command(changed, package, column_index, metadata)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("input_version_id", "c" * 64),
        (
            "batch_identity",
            BatchIdentity("forged-source", BATCH.institution_id, BATCH.business_date),
        ),
        ("run_id", "forged-run"),
        ("raw_sha256", "e" * 64),
        ("schema_version", "forged-schema-version"),
        ("parser_version", "forged-parser-version"),
        ("dedup_version", "forged-dedup-version"),
        ("accepted_content_sha256", "d" * 64),
        ("raw_count", 99),
        ("parsed_count", 99),
        ("accepted_count", 99),
        ("duplicate_count", 99),
        ("conflict_count", 99),
        ("quarantined_count", 99),
    ],
)
def test_mapping_rebuilds_and_compares_every_candidate_field(field: str, value: object) -> None:
    result, package, column_index, metadata = _result(_record(2))
    assert result.candidate is not None
    changed = replace(result, candidate=replace(result.candidate, **{field: value}))

    with pytest.raises(RowMappingContractError, match="mapping.candidate_mismatch"):
        build_input_commit_command(changed, package, column_index, metadata)


@pytest.mark.parametrize("broken", ["missing", "duplicate", "mismatch"])
def test_row_association_contract_fails_closed_without_source_values(broken: str) -> None:
    result, package, column_index, metadata = _result(_record(2, **{"系统流水号": "secret-trace"}))
    classification = result.classification
    if broken == "missing":
        classification = replace(classification, parsed_records=())
    elif broken == "duplicate":
        classification = replace(
            classification, parsed_records=(classification.parsed_records[0],) * 2
        )
    else:
        classification = replace(
            classification,
            rows=(replace(classification.rows[0], canonical_digest="c" * 64),),
        )
    changed = replace(result, classification=classification)
    with pytest.raises(RowMappingContractError) as error:
        build_input_commit_command(changed, package, column_index, metadata)
    assert "secret-trace" not in str(error.value)
    assert "secret-trace" not in repr(error.value)
