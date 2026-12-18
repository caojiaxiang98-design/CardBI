"""Synthetic held-file validation; no source, profile, database or network access."""

import csv
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
import hashlib
import importlib
import importlib.util
import io
from pathlib import Path
import traceback
from collections.abc import Iterator

import pytest

from cardbi.connector.smartbi.encoding import (
    CanonicalCsvEvidence,
    CsvConversionError,
    canonicalize_smartbi_csv,
)
from cardbi.connector.smartbi.output import ReservedOutput, reserve_output
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_COLUMNS,
    CARD_ORDER2_COLUMN_INDEX,
    CARD_ORDER2_DEDUP_VERSION,
    CARD_ORDER2_PARSER_VERSION,
)
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalErrorCode,
    LocalSourceEvidence,
)
from cardbi.local_validation.local_source_artifacts import LocalSourceError
from tests.helpers.local_validation import AUB, NOW, source_evidence


SYNTHETIC_CREDENTIAL = "private-approval"


def api():
    # A missing interface is an assertion RED, rather than a collection error.
    assert importlib.util.find_spec("cardbi.local_validation.ingestion") is not None
    return importlib.import_module("cardbi.local_validation.ingestion")


def row(**updates: str) -> tuple[str, ...]:
    values = [""] * 29
    defaults = {
        "交易时间": "2026/10/17 0:30",
        "系统流水号": "synthetic-trace-001",
        "系统参考号": "private-reference",
        "第三方订单号": "private-order",
        "机构编号": AUB,
        "机构名称": "合成机构",
        "支付通道id": "0001",
        "支付通道名称": "合成通道",
        "支付类型id": "0004",
        "支付类型名称": "卡支付",
        "所属渠道id": "0002",
        "所属渠道": "合成所属渠道",
        "商户号": "0003",
        "商户名称": "合成商户",
        "交易类型": "消费",
        "卡类型": "synthetic-credit",
        "商户币种": "USD",
        "交易金额": "12.34",
        "交易状态": "成功",
        "授权码": SYNTHETIC_CREDENTIAL,
        "卡号前六位": "400000",
        "卡号": "400000******0002",
        "3DS费用": "0",
        "3DS交易标签": "on 3DS",
        "支付通道响应码": "00",
    }
    defaults.update(updates)
    for key, value in defaults.items():
        values[CARD_ORDER2_COLUMN_INDEX[key]] = value
    return tuple(values)


def csv_bytes(rows, *, encoding="utf-8", columns=CARD_ORDER2_COLUMNS):
    text = io.StringIO(newline="")
    writer = csv.writer(text, lineterminator="\r\n")
    writer.writerow(columns)
    writer.writerows(rows)
    return text.getvalue().encode(encoding)


def held_csv(tmp_path, rows, *, encoding="utf-8"):
    original = csv_bytes(rows, encoding=encoding)
    source = tmp_path / "synthetic-source.csv"
    source.write_bytes(original)
    held = canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, len(rows), private_candidate_root=tmp_path / "held"
    )
    evidence = source_evidence()
    evidence = replace(
        evidence,
        reuse_key=replace(
            evidence.reuse_key,
            parser_version=CARD_ORDER2_PARSER_VERSION,
            dedup_version=CARD_ORDER2_DEDUP_VERSION,
        ),
        state=LocalAttemptState.EXTRACTED,
        response_sha256="e" * 64,
        raw_sha256=hashlib.sha256(original).hexdigest(),
        raw_size_bytes=len(original),
        authoritative_count=len(rows),
        exit_code=0,
        safe_error=None,
        cleanup=replace(evidence.cleanup, remote_effect_unknown=False),
    )
    return evidence, held


def validate(tmp_path, evidence, held):
    return api().validate_held_local_source(evidence, held, private_work_root=tmp_path)


def test_validation_scratch_hook_covers_copies_and_verification_conversion(tmp_path):
    evidence, held = held_csv(tmp_path, [row()])
    charged = []
    with held:
        result = api().validate_held_local_source(
            evidence, held, private_work_root=tmp_path, before_write=charged.append
        )
        assert result.accepted_count == 1
        assert sum(charged) == 2 * (held.source_file_size + held.canonical_file_size)


def test_validation_preserves_typed_quota_denial_instead_of_quality_error(tmp_path):
    evidence, held = held_csv(tmp_path, [row()])

    def deny(size):
        raise api().LocalValidationError(LocalErrorCode.LIMIT_EXCEEDED)

    with held, pytest.raises(api().LocalValidationError) as error:
        api().validate_held_local_source(
            evidence, held, private_work_root=tmp_path, before_write=deny
        )
    assert error.value.code is LocalErrorCode.LIMIT_EXCEEDED


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_candidate_uses_held_original_and_real_local_provenance(tmp_path, encoding):
    evidence, held = held_csv(tmp_path, [row()], encoding=encoding)
    original = (tmp_path / "synthetic-source.csv").read_bytes()
    with held:
        # Never reopen the browser/source filename after acquisition.
        (tmp_path / "synthetic-source.csv").unlink()
        candidate = validate(tmp_path, evidence, held)
        assert candidate.evidence == evidence
        assert candidate.source_encoding == encoding
        assert candidate.source_time_interpretation == "Asia/Shanghai"
        assert candidate.qualification_proven is False
        assert (candidate.raw_count, candidate.parsed_count) == (1, 1)
        assert (candidate.accepted_count, candidate.duplicate_count) == (1, 0)
        record = candidate.rows[0]
        assert record.first_observed_run_id == evidence.attempt_id
        assert record.source_resource_id == "card_order2.v1"
        assert record.raw_sha256 == hashlib.sha256(original).hexdigest()
        assert record.transaction_time_utc == datetime(2026, 10, 16, 16, 30, tzinfo=UTC)
        assert record.merchant_id == "0003"
        assert record.payment_channel_id == "0001"
        assert not hasattr(candidate, "committed_at_utc")
        assert not hasattr(candidate, "input_evidence")
        with pytest.raises(FrozenInstanceError):
            candidate.raw_count = 9
        serialized = repr(candidate) + repr(record)
        for private in (
            "private-order",
            "private-reference",
            "private-approval",
            "synthetic-trace-001",
            "400000******0002",
            str(tmp_path),
        ):
            assert private not in serialized


@pytest.mark.parametrize(
    "changes, code",
    [
        ({"timed_out": True}, LocalErrorCode.TIMEOUT),
        ({"state": LocalAttemptState.TIMED_OUT}, LocalErrorCode.TIMEOUT),
        ({"cancel_requested": True}, LocalErrorCode.CANCELLED),
        ({"state": LocalAttemptState.CANCELLED}, LocalErrorCode.CANCELLED),
        ({"state": LocalAttemptState.UNKNOWN}, LocalErrorCode.SOURCE_FAILED),
        ({"state": LocalAttemptState.LAUNCHED}, LocalErrorCode.SOURCE_FAILED),
        ({"state": LocalAttemptState.FAILED}, LocalErrorCode.SOURCE_FAILED),
        ({"exit_code": 1}, LocalErrorCode.SOURCE_FAILED),
        ({"exit_code": None}, LocalErrorCode.SOURCE_FAILED),
        ({"response_sha256": None}, LocalErrorCode.SOURCE_INCOMPLETE),
        ({"authoritative_count": None}, LocalErrorCode.SOURCE_INCOMPLETE),
        ({"authoritative_count": 0}, LocalErrorCode.SOURCE_INCOMPLETE),
        ({"authoritative_count": 2}, LocalErrorCode.SOURCE_INCOMPLETE),
        ({"raw_sha256": None}, LocalErrorCode.SOURCE_INCOMPLETE),
        ({"raw_sha256": "f" * 64}, LocalErrorCode.SOURCE_INCOMPLETE),
        ({"raw_size_bytes": 1}, LocalErrorCode.SOURCE_INCOMPLETE),
        ({"safe_error": LocalErrorCode.LEASE_LOST}, LocalErrorCode.LEASE_LOST),
    ],
)
def test_complete_file_cannot_override_failed_or_incomplete_source(tmp_path, changes, code):
    evidence, held = held_csv(tmp_path, [row()])
    with held, pytest.raises(api().LocalValidationError) as error:
        validate(tmp_path, replace(evidence, **changes), held)
    assert error.value.code is code
    assert str(error.value) == code.value


@pytest.mark.parametrize(
    "changes",
    [
        {"active_process_count": 1},
        {"containment_verified": False},
        {"attempt_id": "other-attempt"},
        {"checked_at_utc": datetime(2026, 10, 18, tzinfo=UTC)},
    ],
)
def test_cleanup_proof_is_bound_to_attempt_and_completion(tmp_path, changes):
    evidence, held = held_csv(tmp_path, [row()])
    with held, pytest.raises(api().LocalValidationError) as error:
        validate(tmp_path, replace(evidence, cleanup=replace(evidence.cleanup, **changes)), held)
    assert error.value.code is LocalErrorCode.CLEANUP_UNKNOWN


def test_unknown_cleanup_count_remains_none_and_rejects_complete_file(tmp_path):
    evidence, held = held_csv(tmp_path, [row()])
    proof = replace(evidence.cleanup, active_process_count=None)
    evidence = replace(evidence, cleanup=proof)
    with held, pytest.raises(api().LocalValidationError) as error:
        validate(tmp_path, evidence, held)
    assert error.value.code is LocalErrorCode.CLEANUP_UNKNOWN
    assert proof.active_process_count is None
    assert evidence.cleanup.active_process_count is None


def test_success_preserves_unknown_remote_effect_without_claiming_remote_cancellation(tmp_path):
    evidence, held = held_csv(tmp_path, [row()])
    evidence = replace(evidence, cleanup=replace(evidence.cleanup, remote_effect_unknown=True))
    with held:
        candidate = validate(tmp_path, evidence, held)
    assert candidate.evidence.cleanup.remote_effect_unknown is True
    assert candidate.accepted_count == 1


@pytest.mark.parametrize("field", ["parser_version", "dedup_version"])
def test_candidate_refuses_mislabeled_parser_contract(tmp_path, field):
    evidence, held = held_csv(tmp_path, [row()])
    with held, pytest.raises(api().LocalValidationError) as error:
        validate(
            tmp_path,
            replace(evidence, reuse_key=replace(evidence.reuse_key, **{field: "other"})),
            held,
        )
    assert error.value.code is LocalErrorCode.SCHEMA_DRIFT


@pytest.mark.parametrize(
    "updates",
    [
        {"机构编号": "other-institution"},
        {"交易时间": "2026/10/18 0:00"},
        {"交易时间": "broken"},
        {"交易金额": "NaN"},
        {"交易金额": "-1.00"},
        {"交易金额": "1.001"},
        {"交易金额": "1e2"},
        {"3DS费用": "no-fee"},
        {"交易状态": "pending"},
        {"商户币种": "usd"},
        {"系统流水号": ""},
        {"系统流水号": "   "},
        {"卡号": "4" + "0" * 14 + "2"},
        {"卡号": "4" + "0" * 14 + "3"},
        {"卡号前六位": "4" + "0" * 14 + "2"},
    ],
)
def test_unit_rejects_bad_identity_quality_or_card_data_without_leaks(tmp_path, updates):
    evidence, held = held_csv(tmp_path, [row(**updates)])
    with held, pytest.raises(api().LocalValidationError) as error:
        validate(tmp_path, evidence, held)
    assert error.value.code is LocalErrorCode.QUALITY_FAILED
    formatted = "".join(traceback.format_exception(error.value))
    assert "private-order" not in formatted
    assert str(tmp_path) not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__


def test_conflict_rejects_entire_unit_including_other_valid_rows(tmp_path):
    evidence, held = held_csv(
        tmp_path, [row(), row(**{"交易金额": "99.99"}), row(**{"系统流水号": "other"})]
    )
    with held, pytest.raises(api().LocalValidationError) as error:
        validate(tmp_path, evidence, held)
    assert error.value.code is LocalErrorCode.QUALITY_FAILED


@pytest.mark.parametrize(
    "field, value",
    [
        ("canonical_sha256", "f" * 64),
        ("canonical_file_size", 1),
        ("source_sha256", "f" * 64),
        ("source_file_size", 1),
        ("parsed_rows", 2),
        ("columns", tuple(reversed(CARD_ORDER2_COLUMNS))),
        ("source_encoding", "gb18030"),
    ],
)
def test_held_metadata_must_equal_actual_original_and_canonical_bytes(tmp_path, field, value):
    evidence, held = held_csv(tmp_path, [row()])
    with held, pytest.raises(api().LocalValidationError):
        validate(tmp_path, evidence, replace(held, **{field: value}))


@pytest.mark.parametrize("closed", [False, True])
def test_unheld_or_closed_csv_cannot_be_promoted_from_metadata(tmp_path, closed):
    evidence, held = held_csv(tmp_path, [row()])
    held.close()
    if not closed:
        held = CanonicalCsvEvidence(
            held.source_file_size,
            held.source_sha256,
            held.canonical_file_size,
            held.canonical_sha256,
            held.columns,
            held.parsed_rows,
            held.source_encoding,
        )
    with pytest.raises(api().LocalValidationError):
        validate(tmp_path, evidence, held)


def test_different_valid_canonical_file_cannot_stand_in_for_original(tmp_path):
    evidence, held = held_csv(tmp_path, [row()])
    other = tmp_path / "other"
    other.mkdir()
    _, alternate = held_csv(other, [row(**{"交易金额": "99.99"})])
    with held, alternate, pytest.raises(api().LocalValidationError):
        # Exercise two genuine held snapshots with internally consistent metadata.
        mixed = replace(
            alternate,
            source_file_size=held.source_file_size,
            source_sha256=held.source_sha256,
            _source_guard=held._source_guard,
        )
        validate(tmp_path, evidence, mixed)


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        csv_bytes([], columns=CARD_ORDER2_COLUMNS[:-1]),
        csv_bytes([], columns=(*CARD_ORDER2_COLUMNS, "CVV")),
        csv_bytes([], columns=(*CARD_ORDER2_COLUMNS[:-1], "CVV")),
        csv_bytes([row()[:-1]]),
        csv_bytes([(*row(), "extra")]),
        csv_bytes([]) + b'"unterminated',
        csv_bytes([row()], encoding="utf-16"),
        csv_bytes([]) + b"\xff\xff\xff\xff\n",
    ],
    ids=[
        "empty",
        "28-columns",
        "30-columns-cvv",
        "29-columns-cvv",
        "short-row",
        "long-row",
        "broken-quote",
        "utf16",
        "invalid-bytes",
    ],
)
def test_existing_converter_closes_encoding_schema_and_csv_gate(tmp_path, payload):
    # Dropping a converter gate must fail this test before parsing is reachable.
    source = tmp_path / "synthetic-invalid.csv"
    source.write_bytes(payload)
    with pytest.raises(CsvConversionError) as error:
        canonicalize_smartbi_csv(
            source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "invalid-held"
        )
    assert str(tmp_path) not in str(error.value)


def test_explicit_mapping_preserves_values_without_sensitive_source_fields():
    from decimal import Decimal

    from cardbi.ingestion.card_order2.models import CardOrder2Record
    from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
    from cardbi.persistence.mapping import map_card_order2_analytical_row

    record = parse_card_order2_row(2, row())
    assert isinstance(record, CardOrder2Record)
    mapped = map_card_order2_analytical_row(
        record,
        CARD_ORDER2_COLUMN_INDEX,
        source_resource_id="card_order2.v1",
        run_id="synthetic-attempt",
        raw_sha256="b" * 64,
    )
    assert mapped.amount == Decimal("12.34")
    assert mapped.three_ds_fee == Decimal("0.00")
    assert mapped.institution_id == AUB
    assert mapped.bin6 == "400000"
    assert mapped.merchant_id == "0003"
    assert mapped.first_observed_run_id == "synthetic-attempt"
    assert mapped.raw_sha256 == "b" * 64
    assert mapped.canonical_digest == record.canonical_digest
    assert not hasattr(mapped, "authorization_code")
    assert not hasattr(mapped, "system_trace_no")
    assert not hasattr(mapped, "third_party_order_no")
    for private in ("private-approval", "private-order", "synthetic-trace-001"):
        assert private not in repr(mapped)


class _SyntheticHeldArtifact:
    """Typed reader seam with a real exclusive output descriptor, no source runner."""

    def __init__(self, owner: "_SyntheticArtifactReader", reserved: ReservedOutput) -> None:
        self.owner = owner
        self._reserved = reserved
        self.response_bytes = owner.response_bytes

    @property
    def reserved_output(self) -> ReservedOutput:
        self.assert_identity()
        return self._reserved

    def assert_identity(self) -> None:
        if not self.owner.active or self.owner.revoked:
            raise LocalSourceError(LocalErrorCode.SOURCE_INCOMPLETE)
        self._reserved.assert_identity()


class _SyntheticArtifactReader:
    """Authenticates an explicit synthetic binding; no other worker fixtures."""

    def __init__(
        self,
        root: Path,
        attempt: LocalAttempt,
        evidence: LocalSourceEvidence,
        payload: bytes,
        response_bytes: bytes,
    ) -> None:
        self.root, self.attempt, self.evidence = root, attempt, evidence
        self.payload, self.response_bytes = payload, response_bytes
        self.active = False
        self.revoked = False
        self.entered = False
        self.exited = False
        self.reject: LocalErrorCode | None = None
        self.reject_on_exit = False
        self.borrowed_alive_after_consumer = False

    @contextmanager
    def hold(
        self, attempt: LocalAttempt, evidence: LocalSourceEvidence
    ) -> Iterator[_SyntheticHeldArtifact]:
        self.entered = True
        if self.reject is not None:
            raise LocalSourceError(self.reject)
        if attempt != self.attempt or evidence != self.evidence:
            raise LocalSourceError(LocalErrorCode.SOURCE_INCOMPLETE)
        with reserve_output(self.root / "synthetic-held.csv") as reserved:
            reserved.path.write_bytes(self.payload)
            self.active = True
            try:
                yield _SyntheticHeldArtifact(self, reserved)
                # Only the owning context may close its borrowed descriptor.
                reserved.assert_identity()
                self.borrowed_alive_after_consumer = True
                if self.reject_on_exit:
                    raise RuntimeError("private-artifact-path-and-response")
            finally:
                self.active = False
                self.exited = True


def _wrapper_case(tmp_path: Path, *, rows=None, encoding="utf-8"):
    rows = (row(),) if rows is None else rows
    payload = csv_bytes(rows, encoding=encoding)
    response = b'{"ok":true,"synthetic_authority":"reader-seam"}'
    evidence = source_evidence()
    evidence = replace(
        evidence,
        reuse_key=replace(
            evidence.reuse_key,
            parser_version=CARD_ORDER2_PARSER_VERSION,
            dedup_version=CARD_ORDER2_DEDUP_VERSION,
        ),
        state=LocalAttemptState.EXTRACTED,
        response_sha256=hashlib.sha256(response).hexdigest(),
        raw_sha256=hashlib.sha256(payload).hexdigest(),
        raw_size_bytes=len(payload),
        authoritative_count=len(rows),
        exit_code=0,
        safe_error=None,
    )
    attempt = LocalAttempt(
        evidence.attempt_id,
        "synthetic-job",
        evidence.reuse_key,
        1,
        LocalAttemptState.LAUNCHED,
        1800,
        "synthetic-admin",
        NOW,
        reserved_at_utc=NOW,
        cleanup=evidence.cleanup,
    )
    return (
        attempt,
        evidence,
        _SyntheticArtifactReader(tmp_path, attempt, evidence, payload, response),
    )


def _validator(tmp_path, attempt, reader, *, loader=None):
    module = api()
    assert hasattr(module, "LocalSourceValidator"), "trusted wrapper is missing"

    def load(attempt_id: str) -> LocalAttempt:
        assert attempt_id == attempt.attempt_id
        return attempt

    return module.LocalSourceValidator(
        trusted_attempt_loader=load if loader is None else loader,
        artifact_store=reader,
        private_work_root=tmp_path,
    )


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_wrapper_converts_real_borrowed_output_and_preserves_candidate_semantics(
    tmp_path,
    encoding,
    monkeypatch,
):
    attempt, evidence, reader = _wrapper_case(tmp_path, encoding=encoding)
    validator = _validator(tmp_path, attempt, reader)
    module = api()
    real_helper = module.validate_held_local_source

    def check_lifetime(evidence, canonical, *, private_work_root):
        assert reader.active
        result = real_helper(evidence, canonical, private_work_root=private_work_root)
        assert reader.active
        return result

    monkeypatch.setattr(module, "validate_held_local_source", check_lifetime)
    candidate = validator.validate_local_source(evidence)
    assert candidate.evidence == evidence
    assert (candidate.raw_count, candidate.accepted_count) == (1, 1)
    assert candidate.source_encoding == encoding
    assert candidate.rows[0].raw_sha256 == hashlib.sha256(reader.payload).hexdigest()
    assert candidate.rows[0].first_observed_run_id == attempt.attempt_id
    assert candidate.evidence.cleanup.remote_effect_unknown is True
    assert not hasattr(candidate, "committed_at_utc")
    assert reader.exited and not reader.active
    assert reader.borrowed_alive_after_consumer


def test_wrapper_does_not_reopen_held_source_path(tmp_path, monkeypatch):
    from cardbi.connector.smartbi import encoding

    attempt, evidence, reader = _wrapper_case(tmp_path)
    real_open = encoding._open_guarded_source

    def reject_artifact_reopen(path):
        assert path != tmp_path / "synthetic-held.csv"
        return real_open(path)

    monkeypatch.setattr(encoding, "_open_guarded_source", reject_artifact_reopen)
    result = _validator(tmp_path, attempt, reader).validate_local_source(evidence)
    assert result.accepted_count == 1


@pytest.mark.parametrize("mismatch", ["attempt-id", "reuse-key", "wrong-type"])
def test_wrapper_rejects_untrusted_attempt_binding_before_artifact_hold(tmp_path, mismatch):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    loaded = (
        replace(attempt, attempt_id="other-attempt")
        if mismatch == "attempt-id"
        else replace(
            attempt, reuse_key=replace(attempt.reuse_key, binding_generation="other-binding")
        )
        if mismatch == "reuse-key"
        else None
    )
    validator = _validator(tmp_path, attempt, reader, loader=lambda _: loaded)
    with pytest.raises(api().LocalValidationError) as error:
        validator.validate_local_source(evidence)
    assert error.value.code is LocalErrorCode.PLAN_STALE
    assert not reader.entered
    assert not (tmp_path / "synthetic-held.csv").exists()


def test_wrapper_missing_trusted_attempt_is_safe(tmp_path):
    attempt, evidence, reader = _wrapper_case(tmp_path)

    def missing(_: str) -> LocalAttempt:
        raise KeyError("private-attempt-path")

    with pytest.raises(api().LocalValidationError) as error:
        _validator(tmp_path, attempt, reader, loader=missing).validate_local_source(evidence)
    assert error.value.code is LocalErrorCode.SOURCE_INCOMPLETE
    assert not reader.entered
    assert "private-attempt-path" not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"timed_out": True}, LocalErrorCode.TIMEOUT),
        ({"cancel_requested": True}, LocalErrorCode.CANCELLED),
        ({"state": LocalAttemptState.FAILED}, LocalErrorCode.SOURCE_FAILED),
        ({"safe_error": LocalErrorCode.LEASE_LOST}, LocalErrorCode.LEASE_LOST),
    ],
)
def test_wrapper_failed_evidence_never_reaches_loader_or_store(tmp_path, changes, expected):
    attempt, evidence, reader = _wrapper_case(tmp_path)

    def forbidden(_: str) -> LocalAttempt:
        raise AssertionError("failed evidence reached loader")

    with pytest.raises(api().LocalValidationError) as error:
        _validator(tmp_path, attempt, reader, loader=forbidden).validate_local_source(
            replace(evidence, **changes)
        )
    assert error.value.code is expected
    assert not reader.entered


def test_wrapper_unknown_cleanup_count_is_not_promoted_by_reader(tmp_path):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    unknown = replace(evidence, cleanup=replace(evidence.cleanup, active_process_count=None))
    with pytest.raises(api().LocalValidationError) as error:
        _validator(tmp_path, attempt, reader).validate_local_source(unknown)
    assert error.value.code is LocalErrorCode.CLEANUP_UNKNOWN
    assert unknown.cleanup.active_process_count is None
    assert not reader.entered


@pytest.mark.parametrize(
    "code",
    [LocalErrorCode.PLAN_EXPIRED, LocalErrorCode.SOURCE_INCOMPLETE, LocalErrorCode.COMMIT_UNKNOWN],
)
def test_wrapper_reader_denial_or_expired_authority_is_preserved(tmp_path, code):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    reader.reject = code
    with pytest.raises(api().LocalValidationError) as error:
        _validator(tmp_path, attempt, reader).validate_local_source(evidence)
    assert error.value.code is code
    assert str(error.value) == code.value
    assert error.value.__cause__ is None and error.value.__suppress_context__


@pytest.mark.parametrize(
    "field, changed",
    [
        ("raw_sha256", "f" * 64),
        ("response_sha256", "f" * 64),
        ("authoritative_count", 2),
        ("launch_event_sha256", "f" * 64),
    ],
)
def test_wrapper_requires_exact_persisted_evidence_not_client_dto_alone(tmp_path, field, changed):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    with pytest.raises(api().LocalValidationError):
        _validator(tmp_path, attempt, reader).validate_local_source(
            replace(evidence, **{field: changed})
        )
    assert not reader.active
    assert not (tmp_path / "synthetic-held.csv").exists()


def test_wrapper_rechecks_private_response_bytes_against_evidence_digest(tmp_path):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    reader.response_bytes = b"different-private-response"
    with pytest.raises(api().LocalValidationError) as error:
        _validator(tmp_path, attempt, reader).validate_local_source(evidence)
    assert error.value.code is LocalErrorCode.SOURCE_INCOMPLETE
    assert "different-private-response" not in str(error.value)


@pytest.mark.parametrize("revoke", ["before", "after-validation", "context-exit"])
def test_wrapper_does_not_return_candidate_after_authority_is_lost(tmp_path, monkeypatch, revoke):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    if revoke == "before":
        reader.revoked = True
    elif revoke == "context-exit":
        reader.reject_on_exit = True
    else:
        real_helper = api().validate_held_local_source

        def revoked_after(*args, **kwargs):
            candidate = real_helper(*args, **kwargs)
            reader.revoked = True
            return candidate

        monkeypatch.setattr(api(), "validate_held_local_source", revoked_after)
    with pytest.raises(api().LocalValidationError) as error:
        _validator(tmp_path, attempt, reader).validate_local_source(evidence)
    assert error.value.code is LocalErrorCode.SOURCE_INCOMPLETE
    assert not reader.active
    assert "private-artifact-path-and-response" not in "".join(
        traceback.format_exception(error.value)
    )


@pytest.mark.parametrize("kind", ["schema", "encoding", "count", "quality"])
def test_wrapper_rejects_bad_actual_original_even_when_seam_authorizes_metadata(tmp_path, kind):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    if kind == "schema":
        reader.payload = csv_bytes([], columns=CARD_ORDER2_COLUMNS[:-1])
    elif kind == "encoding":
        reader.payload = csv_bytes([row()], encoding="utf-16")
    elif kind == "count":
        reader.payload = csv_bytes([])
    else:
        reader.payload = csv_bytes([row(**{"交易金额": "NaN"})])
    evidence = replace(
        evidence,
        raw_sha256=hashlib.sha256(reader.payload).hexdigest(),
        raw_size_bytes=len(reader.payload),
    )
    reader.evidence = evidence
    with pytest.raises(api().LocalValidationError) as error:
        _validator(tmp_path, attempt, reader).validate_local_source(evidence)
    assert error.value.code in (
        LocalErrorCode.SCHEMA_DRIFT,
        LocalErrorCode.SOURCE_INCOMPLETE,
        LocalErrorCode.QUALITY_FAILED,
    )
    assert str(tmp_path) not in str(error.value)
    assert not reader.active


def test_wrapper_does_not_create_unprovisioned_work_root(tmp_path):
    attempt, evidence, reader = _wrapper_case(tmp_path)
    work = tmp_path / "not-provisioned"
    validator = _validator(work, attempt, reader)
    with pytest.raises(api().LocalValidationError):
        validator.validate_local_source(evidence)
    assert not work.exists()
