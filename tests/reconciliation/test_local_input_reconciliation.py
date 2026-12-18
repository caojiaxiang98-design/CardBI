"""Small synthetic source-unit reconciliation, before any durable local commit."""

from dataclasses import replace
from decimal import Decimal

import pytest

from cardbi.local_validation.contracts import LocalErrorCode
from tests.unit.local_validation.test_ingestion import api, held_csv, row, validate


def test_duplicate_counts_are_audit_only_and_amounts_remain_per_currency(tmp_path):
    success = row()
    failure = row(**{"系统流水号": "trace-002", "交易状态": "失败", "交易金额": "7.66"})
    php = row(
        **{
            "系统流水号": "trace-003",
            "商户币种": "PHP",
            "交易金额": "50.00",
            "商户号": "",
            "商户名称": "name-without-id",
        }
    )
    evidence, held = held_csv(tmp_path, [success, success, failure, php, php])
    with held:
        candidate = validate(tmp_path, evidence, held)
        repeat = validate(tmp_path, evidence, held)
    assert candidate == repeat
    assert (
        candidate.raw_count,
        candidate.parsed_count,
        candidate.accepted_count,
        candidate.duplicate_count,
        candidate.conflict_count,
        candidate.quarantined_count,
    ) == (5, 5, 3, 2, 0, 0)
    assert len(candidate.rows) == 3
    assert sum(r.amount for r in candidate.rows if r.currency == "USD") == Decimal("20.00")
    assert sum(r.amount for r in candidate.rows if r.currency == "PHP") == Decimal("50.00")
    assert sum(r.status.value == "成功" for r in candidate.rows) == 2
    assert sum(r.status.value == "失败" for r in candidate.rows) == 1
    assert len({r.row_version_id for r in candidate.rows}) == 3
    assert next(r for r in candidate.rows if r.currency == "PHP").merchant_id == ""
    assert len(candidate.member_sha256) == len(candidate.accepted_content_sha256) == 64


def test_zero_requires_authoritative_zero_not_missing_count(tmp_path):
    evidence, held = held_csv(tmp_path, [])
    with held:
        candidate = validate(tmp_path, evidence, held)
        assert (candidate.raw_count, candidate.accepted_count, candidate.rows) == (0, 0, ())
        with pytest.raises(api().LocalValidationError) as error:
            validate(tmp_path, replace(evidence, authoritative_count=None), held)
        assert error.value.code is LocalErrorCode.SOURCE_INCOMPLETE
    assert evidence.authoritative_count == 0


def test_member_digests_bind_key_content_and_raw_provenance(tmp_path):
    outputs = []
    for index, changes in enumerate(({}, {"系统流水号": "other-key"}, {"交易金额": "99.99"})):
        work = tmp_path / str(index)
        work.mkdir()
        evidence, held = held_csv(work, [row(**changes)])
        with held:
            outputs.append(validate(work, evidence, held))
    assert len({c.member_sha256 for c in outputs}) == 3
    assert len({c.accepted_content_sha256 for c in outputs}) == 3
    assert len({c.rows[0].candidate_key_digest for c in outputs}) == 2
    assert len({c.rows[0].row_version_id for c in outputs}) == 3


def test_member_digest_changes_for_same_content_in_other_raw_or_attempt(tmp_path):
    first = tmp_path / "first"
    bom = tmp_path / "bom"
    first.mkdir()
    bom.mkdir()
    evidence, held = held_csv(first, [row()])
    bom_evidence, bom_held = held_csv(bom, [row()], encoding="utf-8-sig")
    with held, bom_held:
        original = validate(first, evidence, held)
        other_raw = validate(bom, bom_evidence, bom_held)
        other_attempt = replace(
            evidence,
            attempt_id="another-attempt",
            cleanup=replace(evidence.cleanup, attempt_id="another-attempt"),
        )
        other_run = validate(first, other_attempt, held)
    assert len({c.accepted_content_sha256 for c in (original, other_raw, other_run)}) == 1
    assert len({c.member_sha256 for c in (original, other_raw, other_run)}) == 3
    assert original.rows[0].row_version_id == other_raw.rows[0].row_version_id
    assert original.rows[0].row_version_id == other_run.rows[0].row_version_id
