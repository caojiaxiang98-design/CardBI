import codecs
import csv
import hashlib
import json
import os
import threading
import time
import traceback
import tracemalloc
from dataclasses import FrozenInstanceError, replace
from datetime import date
from pathlib import Path

import pytest

from cardbi.connector.smartbi.encoding import (
    CanonicalCsvEvidence,
    CsvConversionError,
    CsvConversionErrorCode,
    CsvConversionLimits,
    canonicalize_gb18030_csv,
)
from cardbi.connector.smartbi import encoding
from cardbi.contracts.batch import BatchIdentity
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMNS


SYNTHETIC_CREDENTIAL = "sensitive-" + "fragment-9f17"
ENCODING_FIXTURES = Path(__file__).parents[3] / "fixtures" / "card_order2_v1" / "encoding"


@pytest.mark.parametrize("source_encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_optional_write_hook_charges_actual_snapshot_canonical_and_copy_bytes(
    tmp_path, source_encoding
):
    content = _source_bytes([_row(**{"商户名称": "中文商户"})], source_encoding=source_encoding)
    source = tmp_path / "source.csv"
    source.write_bytes(content)
    charges = []
    with encoding.canonicalize_smartbi_csv(
        source,
        CARD_ORDER2_COLUMNS,
        1,
        private_candidate_root=tmp_path / "candidate",
        before_write=charges.append,
    ) as held:
        assert sum(charges) == len(content) + held.canonical_file_size
        before = sum(charges)
        held.copy_source_snapshot_to(tmp_path / "original-copy.csv", before_write=charges.append)
        held.copy_canonical_to(tmp_path / "canonical-copy.csv", before_write=charges.append)
        assert sum(charges) - before == len(content) + held.canonical_file_size
        assert (tmp_path / "original-copy.csv").read_bytes() == content
        assert (tmp_path / "canonical-copy.csv").read_bytes() == _source_bytes(
            [_row(**{"商户名称": "中文商户"})], source_encoding="utf-8", lineterminator="\n"
        )
        assert b"\xef\xbb\xbf" not in (tmp_path / "canonical-copy.csv").read_bytes()[:3]


def test_write_hook_denial_precedes_snapshot_byte_effect(tmp_path):
    source = tmp_path / "source.csv"
    source.write_bytes(_source_bytes([_row()], source_encoding="utf-8"))

    class Denied(RuntimeError):
        pass

    def deny(size):
        assert size > 0
        raise Denied("closed-test-marker")

    with pytest.raises(Denied):
        encoding.canonicalize_smartbi_csv(
            source,
            CARD_ORDER2_COLUMNS,
            1,
            private_candidate_root=tmp_path / "candidate",
            before_write=deny,
        )
    assert all(
        path.stat().st_size == 0 for path in (tmp_path / "candidate").rglob("*") if path.is_file()
    )


def test_readonly_canonical_assert_preserves_positions_and_never_copies(tmp_path, monkeypatch):
    source = tmp_path / "source.csv"
    source.write_bytes(_source_bytes([_row()], source_encoding="utf-8"))
    with encoding.canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "candidate"
    ) as held:
        held._source_guard.stream.seek(3)
        held._canonical_guard.stream.seek(5)
        monkeypatch.setattr(
            encoding,
            "_copy_retained_source",
            lambda *a, **k: pytest.fail("verification wrote copy"),
        )
        held.assert_identity()
        assert held._source_guard.stream.tell() == 3
        assert held._canonical_guard.stream.tell() == 5
        with pytest.raises(CsvConversionError):
            replace(held, source_sha256="f" * 64).assert_identity()
        with pytest.raises(CsvConversionError):
            replace(held, canonical_sha256="f" * 64).assert_identity()
    with pytest.raises(CsvConversionError):
        held.assert_identity()


def test_write_hook_denies_canonical_and_publication_copy_before_byte_effect(tmp_path):
    source = tmp_path / "source.csv"
    content = _source_bytes([_row()], source_encoding="utf-8")
    source.write_bytes(content)
    remaining = len(content)

    class Denied(RuntimeError):
        pass

    def admit(size):
        nonlocal remaining
        if size > remaining:
            raise Denied()
        remaining -= size

    with pytest.raises(Denied):
        encoding.canonicalize_smartbi_csv(
            source,
            CARD_ORDER2_COLUMNS,
            1,
            private_candidate_root=tmp_path / "denied-canonical",
            before_write=admit,
        )
    assert remaining == 0  # Source snapshot fitted; canonical header was refused.
    with encoding.canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "held"
    ) as held:
        destination = tmp_path / "copy-dir"
        destination.mkdir()
        with pytest.raises(Denied):
            held.copy_canonical_to(destination / "copy.csv", before_write=admit)
        assert not (destination / "copy.csv").exists()
        assert all(p.stat().st_size == 0 for p in destination.iterdir() if p.is_file())


def test_reserved_snapshot_never_reopens_source_path(tmp_path, monkeypatch):
    from cardbi.connector.smartbi.output import reserve_output

    source = tmp_path / "source.csv"
    content = _source_bytes([_row()], source_encoding="utf-8")
    original_open = encoding._open_guarded_source

    def reject_source_reopen(path):
        assert path != source, "the reserved output must be read through its original descriptor"
        return original_open(path)

    monkeypatch.setattr(encoding, "_open_guarded_source", reject_source_reopen)
    with reserve_output(source) as reserved:
        source.write_bytes(content)
        with encoding.canonicalize_smartbi_csv(
            source,
            CARD_ORDER2_COLUMNS,
            1,
            private_candidate_root=tmp_path / "candidate",
            reserved_output=reserved,
        ) as evidence:
            assert evidence.source_sha256 == hashlib.sha256(content).hexdigest()
            assert evidence.parsed_rows == 1


def test_closed_reservation_cannot_be_used_for_snapshot(tmp_path):
    from cardbi.connector.smartbi.output import reserve_output

    source = tmp_path / "source.csv"
    with reserve_output(source) as reserved:
        source.write_bytes(_source_bytes([_row()], source_encoding="utf-8"))
    with pytest.raises(CsvConversionError) as error:
        encoding.canonicalize_smartbi_csv(
            source,
            CARD_ORDER2_COLUMNS,
            1,
            private_candidate_root=tmp_path / "candidate",
            reserved_output=reserved,
        )
    assert error.value.code.value == "SMARTBI_OUTPUT_IDENTITY_MISMATCH"


def _row(**updates: str) -> list[str]:
    values = [f"synthetic-{index}" for index in range(29)]
    for name, value in updates.items():
        values[CARD_ORDER2_COLUMNS.index(name)] = value
    return values


def _source_bytes(
    rows: list[list[str]], *, source_encoding: str = "gb18030", lineterminator: str = "\r\n"
) -> bytes:
    from io import StringIO

    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator=lineterminator)
    writer.writerow(CARD_ORDER2_COLUMNS)
    writer.writerows(rows)
    return stream.getvalue().encode(source_encoding)


def _convert(
    tmp_path: Path,
    content: bytes,
    *,
    expected_rows: int = 1,
    limits: CsvConversionLimits | None = None,
) -> tuple[Path, Path, CanonicalCsvEvidence]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "source-export.csv"
    canonical = tmp_path / "candidate" / "data.csv"
    source.write_bytes(content)
    evidence = encoding.canonicalize_smartbi_csv(
        source,
        CARD_ORDER2_COLUMNS,
        expected_rows,
        limits=limits or CsvConversionLimits(),
        private_candidate_root=tmp_path / "candidate",
    )
    evidence.copy_canonical_to(canonical)
    return source, canonical, evidence


@pytest.mark.parametrize("field_limit", [128, 200_000])
@pytest.mark.parametrize("ambient_limit", [64, 300_000])
def test_source_unit_uses_conversion_field_limit_and_restores_ambient(
    tmp_path: Path, field_limit: int, ambient_limit: int
) -> None:
    row = _row(
        **{"交易时间": "2026/8/8 12:00", "机构编号": "inst-001", "商户名称": "x" * field_limit}
    )
    _, _, evidence = _convert(
        tmp_path, _source_bytes([row]), limits=CsvConversionLimits(max_field_chars=field_limit)
    )
    observed_limits = []
    gated = evidence.with_effect_gate(lambda: observed_limits.append(csv.field_size_limit()))
    previous = csv.field_size_limit(ambient_limit)
    try:
        gated.validate_source_unit(BatchIdentity("card_order2.v1", "inst-001", date(2026, 8, 8)))
        assert observed_limits == [field_limit]
        assert csv.field_size_limit() == ambient_limit
    finally:
        csv.field_size_limit(previous)
        evidence.close()


@pytest.mark.parametrize("failure", ["institution", "date", "pan", "cancel"])
def test_source_unit_restores_limit_and_rewinds_after_failure(tmp_path: Path, failure: str) -> None:
    row = _row(**{"交易时间": "2026/8/8 12:00", "机构编号": "inst-001", "商户名称": "x" * 256})
    if failure == "pan":
        row[21] = "4" + "1" * 15
    _, _, evidence = _convert(
        tmp_path, _source_bytes([row]), limits=CsvConversionLimits(max_field_chars=256)
    )
    batch = BatchIdentity(
        "card_order2.v1",
        "other" if failure == "institution" else "inst-001",
        date(2026, 8, 9) if failure == "date" else date(2026, 8, 8),
    )
    expected = {
        "institution": "SMARTBI_INSTITUTION_MISMATCH",
        "date": "SMARTBI_BUSINESS_DATE_MISMATCH",
        "pan": "SMARTBI_PROHIBITED_CARD_DATA",
        "cancel": "cancelled",
    }[failure]
    observed_limits = []

    def gate() -> None:
        observed_limits.append(csv.field_size_limit())
        if failure == "cancel":
            raise KeyboardInterrupt("cancelled")

    previous = csv.field_size_limit(64)
    try:
        with pytest.raises(
            KeyboardInterrupt if failure == "cancel" else ValueError, match=expected
        ):
            evidence.with_effect_gate(gate).validate_source_unit(batch)
        assert observed_limits == [256]
        assert csv.field_size_limit() == 64
        # Failure must leave the held stream readable and positioned for reuse.
        assert evidence._canonical_guard is not None
        assert evidence._canonical_guard.stream.tell() == 0
        evidence.copy_canonical_to(tmp_path / "after-failure.csv")
        assert (tmp_path / "after-failure.csv").stat().st_size == evidence.canonical_file_size
    finally:
        csv.field_size_limit(previous)
        evidence.close()


def test_source_unit_waits_for_shared_csv_limit_lock(tmp_path: Path) -> None:
    row = _row(**{"交易时间": "2026/8/8 12:00", "机构编号": "inst-001"})
    _, _, evidence = _convert(tmp_path, _source_bytes([row]))
    started = threading.Event()
    finished = threading.Event()
    failures: list[BaseException] = []

    def validate() -> None:
        started.set()
        try:
            evidence.validate_source_unit(
                BatchIdentity("card_order2.v1", "inst-001", date(2026, 8, 8))
            )
        except BaseException as error:
            failures.append(error)
        finally:
            finished.set()

    worker = threading.Thread(target=validate)
    try:
        with encoding._CSV_LIMIT_LOCK:
            worker.start()
            assert started.wait(2)
            assert not finished.wait(0.1)
        assert finished.wait(2)
        assert not failures
    finally:
        worker.join(2)
        evidence.close()


def test_source_unit_validation_streams_without_collecting_rows(tmp_path: Path) -> None:
    row = _row(**{"交易时间": "2026/8/8 12:00", "机构编号": "inst-001", "商户名称": "x" * 1024})
    _, _, evidence = _convert(tmp_path, _source_bytes([row] * 2_000), expected_rows=2_000)
    checked = 0

    def gate() -> None:
        nonlocal checked
        checked += 1

    tracemalloc.start()
    try:
        evidence.with_effect_gate(gate).validate_source_unit(
            BatchIdentity("card_order2.v1", "inst-001", date(2026, 8, 8))
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        evidence.close()
    assert checked == 2_000
    assert peak < 1_000_000


@pytest.mark.parametrize("source_encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_detects_encoding_and_normalizes_csv_without_changing_source_bytes(
    tmp_path: Path, source_encoding: str
) -> None:
    row = _row(**{"商户名称": '𠀀号,"门店"\r\n分店'})
    source_bytes = _source_bytes([row], source_encoding=source_encoding)

    source, canonical, evidence = _convert(tmp_path, source_bytes)

    canonical_bytes = canonical.read_bytes()
    assert source.read_bytes() == source_bytes
    assert not canonical_bytes.startswith(b"\xef\xbb\xbf")
    assert canonical_bytes.decode("utf-8", errors="strict")
    from io import StringIO

    expected_stream = StringIO(newline="")
    expected_writer = csv.writer(expected_stream, lineterminator="\n")
    expected_writer.writerow(CARD_ORDER2_COLUMNS)
    expected_writer.writerow(row)
    assert canonical_bytes == expected_stream.getvalue().encode("utf-8")
    with canonical.open("r", encoding="utf-8", newline="") as stream:
        parsed = list(csv.reader(stream, strict=True))
    assert parsed == [list(CARD_ORDER2_COLUMNS), row]
    assert evidence == CanonicalCsvEvidence(
        source_file_size=len(source_bytes),
        source_sha256=hashlib.sha256(source_bytes).hexdigest(),
        canonical_file_size=len(canonical_bytes),
        canonical_sha256=hashlib.sha256(canonical_bytes).hexdigest(),
        columns=CARD_ORDER2_COLUMNS,
        parsed_rows=1,
        source_encoding=source_encoding,
    )
    with pytest.raises(FrozenInstanceError):
        evidence.parsed_rows = 2  # type: ignore[misc]
    evidence.close()


def test_header_only_zero_row_export_is_valid(tmp_path: Path) -> None:
    _, canonical, evidence = _convert(tmp_path, _source_bytes([]), expected_rows=0)

    assert evidence.parsed_rows == 0
    assert canonical.read_text(encoding="utf-8").count("\n") == 1


@pytest.mark.parametrize("source_encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_synthetic_byte_fixtures_have_exact_evidence(tmp_path: Path, source_encoding: str) -> None:
    fixture = json.loads((ENCODING_FIXTURES / "synthetic-exports.json").read_text())["exports"][
        source_encoding
    ]
    original = bytes.fromhex(fixture["hex"])
    _, canonical, evidence = _convert(tmp_path, original)
    with evidence:
        retained = tmp_path / "retained.csv"
        evidence.copy_source_snapshot_to(retained)
        assert retained.read_bytes() == original
        assert evidence.source_encoding == source_encoding
        assert evidence.source_file_size == fixture["size"]
        assert evidence.source_sha256 == fixture["sha256"]
        expected = json.loads((ENCODING_FIXTURES / "canonical.json").read_text())
        assert canonical.read_bytes() == bytes.fromhex(expected["hex"])


@pytest.mark.parametrize("source_encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_header_only_detection_records_exact_encoding(tmp_path: Path, source_encoding: str) -> None:
    with _convert(tmp_path, _source_bytes([], source_encoding=source_encoding), expected_rows=0)[
        2
    ] as evidence:
        assert evidence.source_encoding == source_encoding


@pytest.mark.parametrize(
    "content",
    [
        _source_bytes([_row()], source_encoding="utf-8") + b"\xff",
        _source_bytes([_row()], source_encoding="utf-8-sig") + b"\xff",
        _source_bytes([_row()]) + b"\xff",
        _source_bytes([_row(**{"商户名称": "\ufffd"})], source_encoding="utf-8"),
        _source_bytes([_row(**{"商户名称": "\ufffd"})]),
        codecs.BOM_UTF8 + _source_bytes([_row()]),
        _source_bytes([_row()], source_encoding="utf-16"),
        _source_bytes([_row()], source_encoding="utf-32"),
        codecs.BOM_UTF16_BE + _source_bytes([_row()], source_encoding="utf-16-be"),
        b"+/v8" + _source_bytes([_row()]),
        "\ufeff".encode("gb18030") + _source_bytes([_row()]),
    ],
    ids=[
        "bad-utf8",
        "bad-bom-utf8",
        "bad-gb18030",
        "replacement-utf8",
        "replacement-gb",
        "bom-lies",
        "utf16",
        "utf32",
        "utf16-be",
        "unknown-bom",
        "gb-unicode-marker",
    ],
)
def test_invalid_or_unsupported_encoding_never_leaves_candidates(
    tmp_path: Path, content: bytes
) -> None:
    with pytest.raises(CsvConversionError):
        _convert(tmp_path, content)
    assert not (tmp_path / "candidate" / "data.csv").exists()
    assert not list((tmp_path / "candidate").glob(".cardbi-*"))


@pytest.mark.parametrize("source_encoding", ["utf-8", "utf-8-sig", "gb18030"])
@pytest.mark.parametrize("change", ["reordered", "duplicate", "fuzzy", "double-bom"])
def test_detection_requires_exact_ordered_header(
    tmp_path: Path, source_encoding: str, change: str
) -> None:
    content = _source_bytes([_row()], source_encoding=source_encoding)
    text = content.decode(source_encoding)
    if change == "reordered":
        text = text.replace("交易时间,系统流水号", "系统流水号,交易时间", 1)
    elif change == "duplicate":
        text = text.replace("系统流水号", "交易时间", 1)
    elif change == "fuzzy":
        text = " " + text
    else:
        text = "\ufeff\ufeff" + text
    with pytest.raises(CsvConversionError):
        _convert(tmp_path, text.encode(source_encoding))
    assert not (tmp_path / "candidate" / "data.csv").exists()


def test_ambiguous_header_candidates_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exact Chinese headers cannot naturally match both codecs. Simulate a decoder
    # boundary collision while keeping snapshot acquisition and rejection real.
    real_reader = encoding._bounded_records

    def ambiguous_reader(stream, limits, source_encoding="gb18030"):
        return real_reader(stream, limits, "utf-8")

    monkeypatch.setattr(encoding, "_bounded_records", ambiguous_reader)
    with pytest.raises(CsvConversionError) as caught:
        _convert(tmp_path, _source_bytes([_row()], source_encoding="utf-8"))
    assert caught.value.code is CsvConversionErrorCode.INVALID_ENCODING
    assert not list((tmp_path / "candidate").glob(".cardbi-*"))


def test_unknown_encoding_contract_fails_before_reading_source(tmp_path: Path) -> None:
    with pytest.raises(CsvConversionError) as caught:
        encoding.canonicalize_smartbi_csv(
            tmp_path / "absent.csv",
            CARD_ORDER2_COLUMNS,
            0,
            encoding_contract="unknown",
            private_candidate_root=tmp_path / "candidate",
        )
    assert caught.value.code is CsvConversionErrorCode.INVALID_ENCODING
    assert not (tmp_path / "candidate").exists()


@pytest.mark.parametrize("value", ["UTF-8", "utf8", "utf-16", "", None])
def test_evidence_rejects_noncontract_encoding(tmp_path: Path, value: object) -> None:
    with _convert(tmp_path, _source_bytes([_row()]))[2] as evidence:
        with pytest.raises(ValueError):
            replace(evidence, source_encoding=value)


def test_legacy_entry_point_cannot_mislabel_utf8_as_v1_gb18030(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    source.write_bytes(_source_bytes([_row()], source_encoding="utf-8"))
    with pytest.raises(CsvConversionError):
        canonicalize_gb18030_csv(
            source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "candidate"
        )
    source.write_bytes(_source_bytes([_row()]))
    with canonicalize_gb18030_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "candidate"
    ) as evidence:
        assert evidence.source_encoding == "gb18030"


@pytest.mark.parametrize("source_encoding", ["utf-8", "utf-8-sig", "gb18030"])
def test_detection_uses_snapshot_after_original_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_encoding: str
) -> None:
    source = tmp_path / "source.csv"
    original = _source_bytes([_row()], source_encoding=source_encoding)
    source.write_bytes(original)
    real_detector = encoding._detect_source_encoding

    def replace_before_decode(stream, limits):
        stream.seek(0)
        assert stream.read() == original
        replacement = tmp_path / "replacement.csv"
        replacement.write_bytes(b"unrelated replacement")
        replacement.replace(source)
        return real_detector(stream, limits)

    monkeypatch.setattr(encoding, "_detect_source_encoding", replace_before_decode)
    with encoding.canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "candidate"
    ) as evidence:
        copied = tmp_path / "retained.csv"
        evidence.copy_source_snapshot_to(copied)
        assert copied.read_bytes() == original
        assert evidence.source_sha256 == hashlib.sha256(original).hexdigest()
        assert evidence.source_encoding == source_encoding
    assert source.read_bytes() == b"unrelated replacement"


def test_source_mutation_during_snapshot_acquisition_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.csv"
    source.write_bytes(_source_bytes([_row()]))
    real_hash = encoding._hash_stream

    def mutate_original(stream):
        result = real_hash(stream)
        # Exercise metadata drift during the acquisition verification pass.
        os.utime(source, ns=(1, 1))
        return result

    monkeypatch.setattr(encoding, "_hash_stream", mutate_original)
    with pytest.raises(CsvConversionError) as caught:
        encoding.canonicalize_smartbi_csv(
            source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=tmp_path / "candidate"
        )
    assert caught.value.code is CsvConversionErrorCode.SOURCE_CHANGED
    assert not list((tmp_path / "candidate").glob(".cardbi-*"))


@pytest.mark.parametrize("source_encoding", ["utf-8", "utf-8-sig", "gb18030"])
@pytest.mark.parametrize("tail", [b"\xff", "\ufffd".encode("utf-8")])
def test_bad_data_after_header_read_ahead_fails_closed(
    tmp_path: Path, source_encoding: str, tail: bytes
) -> None:
    # Ensure detection cannot validate only TextIOWrapper's first buffer.
    prefix = _source_bytes([_row(**{"商户名称": "x" * 20_000})], source_encoding=source_encoding)
    if tail != b"\xff":
        tail = "\ufffd".encode(source_encoding if source_encoding != "utf-8-sig" else "utf-8")
    with pytest.raises(CsvConversionError) as caught:
        _convert(tmp_path, prefix + tail)
    assert caught.value.code is CsvConversionErrorCode.INVALID_ENCODING
    assert not list((tmp_path / "candidate").glob(".cardbi-*"))


@pytest.mark.parametrize("source_encoding", ["utf-8", "utf-8-sig", "gb18030"])
@pytest.mark.parametrize(
    "bound", ["source", "field", "record-chars", "record-bytes", "columns", "count", "output"]
)
def test_detected_encoding_preserves_all_conversion_guards(
    tmp_path: Path, source_encoding: str, bound: str
) -> None:
    row = _row(**{"商户名称": "界" * 400})
    limits = CsvConversionLimits()
    expected_rows = 1
    if bound == "source":
        limits = replace(limits, max_source_bytes=100)
        code = CsvConversionErrorCode.SOURCE_TOO_LARGE
    elif bound == "field":
        limits = replace(limits, max_field_chars=100)
        code = CsvConversionErrorCode.FIELD_TOO_LARGE
    elif bound == "record-chars":
        limits = replace(limits, max_record_chars=500)
        code = CsvConversionErrorCode.RECORD_TOO_LARGE
    elif bound == "record-bytes":
        limits = replace(limits, max_record_bytes=1000)
        code = CsvConversionErrorCode.RECORD_TOO_LARGE
    elif bound == "columns":
        row.pop()
        code = CsvConversionErrorCode.ROW_WIDTH_MISMATCH
    elif bound == "count":
        expected_rows = 2
        code = CsvConversionErrorCode.ROW_COUNT_MISMATCH
    else:
        limits = replace(limits, max_canonical_bytes=100)
        code = CsvConversionErrorCode.OUTPUT_TOO_LARGE
    with pytest.raises(CsvConversionError) as caught:
        _convert(
            tmp_path,
            _source_bytes([row], source_encoding=source_encoding),
            expected_rows=expected_rows,
            limits=limits,
        )
    assert caught.value.code is code
    assert not list((tmp_path / "candidate").glob(".cardbi-*"))


@pytest.mark.parametrize("bound", ["max_record_chars", "max_record_bytes"])
@pytest.mark.parametrize("quoted", [False, True])
def test_crlf_final_byte_cannot_bypass_record_bound(
    tmp_path: Path, bound: str, quoted: bool
) -> None:
    row = _row(**{"商户名称": "x" * 600})
    if quoted:
        row[-1] = "quoted,final"
    content = _source_bytes([row], source_encoding="utf-8")
    last_record = content.split(b"\r\n")[1] + b"\r\n"
    measured = len(last_record.decode("utf-8")) if bound == "max_record_chars" else len(last_record)
    limits = replace(CsvConversionLimits(), **{bound: measured - 1})
    with pytest.raises(CsvConversionError) as caught:
        _convert(tmp_path, content, limits=limits)
    assert caught.value.code is CsvConversionErrorCode.RECORD_TOO_LARGE


@pytest.mark.parametrize("final_value", ["final,field", 'final "quoted", field'])
def test_quoted_final_field_without_trailing_newline_is_valid(
    tmp_path: Path, final_value: str
) -> None:
    row = _row()
    row[-1] = final_value
    content = _source_bytes([row]).removesuffix(b"\r\n")

    _, canonical, evidence = _convert(tmp_path, content)

    with canonical.open("r", encoding="utf-8", newline="") as stream:
        assert list(csv.reader(stream, strict=True))[-1] == row
    evidence.close()


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (
            _source_bytes([_row()]).replace("交易时间".encode("gb18030"), b"wrong", 1),
            CsvConversionErrorCode.SCHEMA_MISMATCH,
        ),
        (_source_bytes([_row()[:-1]]), CsvConversionErrorCode.ROW_WIDTH_MISMATCH),
        (_source_bytes([_row() + ["extra"]]), CsvConversionErrorCode.TOO_MANY_COLUMNS),
        (_source_bytes([[]]), CsvConversionErrorCode.EMPTY_RECORD),
        (b"\xff\xff\xff", CsvConversionErrorCode.INVALID_ENCODING),
        ((_source_bytes([_row()]) + b'"partial'), CsvConversionErrorCode.INVALID_CSV),
    ],
)
def test_malformed_source_fails_closed_without_candidate(
    tmp_path: Path, content: bytes, code: CsvConversionErrorCode
) -> None:
    source = tmp_path / "source-export.csv"
    output = tmp_path / "candidate" / "data.csv"
    source.write_bytes(content)

    with pytest.raises(CsvConversionError) as exc_info:
        encoding.canonicalize_smartbi_csv(
            source,
            CARD_ORDER2_COLUMNS,
            1,
            private_candidate_root=tmp_path / "candidate",
        )

    assert exc_info.value.code is code
    assert str(exc_info.value) == code.value
    assert str(tmp_path) not in repr(exc_info.value)
    assert not output.exists()


def test_cli_row_count_excludes_header_and_must_match(tmp_path: Path) -> None:
    content = _source_bytes([_row(), _row()])

    with pytest.raises(CsvConversionError) as exc_info:
        _convert(tmp_path, content, expected_rows=1)

    assert exc_info.value.code is CsvConversionErrorCode.ROW_COUNT_MISMATCH


def test_only_authoritative_card_order2_columns_are_accepted(tmp_path: Path) -> None:
    alternate_columns = ("alternate", *CARD_ORDER2_COLUMNS[1:])
    source = tmp_path / "source.csv"
    output = tmp_path / "candidate" / "data.csv"
    from io import StringIO

    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(alternate_columns)
    writer.writerow(_row())
    source.write_bytes(stream.getvalue().encode("gb18030"))

    with pytest.raises(CsvConversionError) as exc_info:
        encoding.canonicalize_smartbi_csv(
            source,
            alternate_columns,
            1,
            private_candidate_root=tmp_path / "candidate",
        )

    assert exc_info.value.code is CsvConversionErrorCode.SCHEMA_MISMATCH
    assert not output.exists()


def test_configured_field_and_record_bounds_are_enforced(tmp_path: Path) -> None:
    limits = CsvConversionLimits(
        max_source_bytes=1_000_000,
        max_field_chars=32,
        max_record_chars=1_000,
        max_columns=29,
    )
    within = _row()
    within[CARD_ORDER2_COLUMNS.index("商户名称")] = "x" * 32
    _convert(tmp_path / "within", _source_bytes([within]), limits=limits)
    too_large = _row()
    too_large[CARD_ORDER2_COLUMNS.index("商户名称")] = "x" * 33

    with pytest.raises(CsvConversionError) as exc_info:
        _convert(tmp_path / "large", _source_bytes([too_large]), limits=limits)

    assert exc_info.value.code is CsvConversionErrorCode.FIELD_TOO_LARGE


def test_source_size_and_column_bounds_fail_closed(tmp_path: Path) -> None:
    content = _source_bytes([_row()])
    source = tmp_path / "source.csv"
    source.write_bytes(content)

    cases = [
        (("x",) * 30, CsvConversionLimits(max_columns=29), CsvConversionErrorCode.TOO_MANY_COLUMNS),
        (
            CARD_ORDER2_COLUMNS,
            CsvConversionLimits(max_source_bytes=len(content) - 1),
            CsvConversionErrorCode.SOURCE_TOO_LARGE,
        ),
    ]
    for columns, limits, code in cases:
        with pytest.raises(CsvConversionError) as exc_info:
            encoding.canonicalize_smartbi_csv(
                source,
                columns,
                1,
                limits=limits,
                private_candidate_root=tmp_path / "candidate",
            )
        assert exc_info.value.code is code


def test_conversion_has_no_public_output_collision_contract(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    output_root = tmp_path / "candidate"
    output_root.mkdir()
    output = output_root / "data.csv"
    source.write_bytes(_source_bytes([_row()]))
    output.write_bytes(b"keep")

    with encoding.canonicalize_smartbi_csv(
        source,
        CARD_ORDER2_COLUMNS,
        1,
        private_candidate_root=output_root,
    ) as evidence:
        copied = tmp_path / "published.csv"
        evidence.copy_canonical_to(copied)

    assert output.read_bytes() == b"keep"
    assert copied.exists()


@pytest.mark.parametrize("boundary", ["parse", "publication"])
@pytest.mark.parametrize("operation", ["rewrite", "replace"])
def test_success_is_bound_to_retained_snapshot_when_original_changes(
    tmp_path: Path, boundary: str, operation: str
) -> None:
    source = tmp_path / "source.csv"
    output_root = tmp_path / "candidate"
    output = output_root / "data.csv"
    source_bytes = _source_bytes([_row(**{"商户名称": "x" * 200_000})])
    changed_bytes = source_bytes.replace(b"synthetic-1", b"synthetic-X", 1)
    source.write_bytes(source_bytes)
    changed_or_denied = threading.Event()
    denied: list[OSError] = []

    def mutate() -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            visible = (
                output.exists()
                if boundary == "publication"
                else bool(list(output_root.glob(".cardbi-canonical-*")))
            )
            if visible:
                break
            time.sleep(0.001)
        try:
            if operation == "rewrite":
                source.write_bytes(changed_bytes)
            else:
                replacement = tmp_path / f"replacement-{boundary}.csv"
                replacement.write_bytes(changed_bytes)
                replacement.replace(source)
        except OSError as error:
            denied.append(error)
        finally:
            changed_or_denied.set()

    thread = threading.Thread(target=mutate)
    thread.start()
    evidence = encoding.canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=output_root
    )
    assert changed_or_denied.wait(5)
    thread.join(5)

    copied = tmp_path / f"retained-{boundary}-{operation}.csv"
    copied_evidence = evidence.copy_source_snapshot_to(copied)
    assert copied.read_bytes() == source_bytes
    assert copied_evidence.file_size == len(source_bytes)
    assert copied_evidence.sha256 == evidence.source_sha256
    if not denied:
        assert source.read_bytes() == changed_bytes
    evidence.close()


def test_snapshot_copy_lifetime_is_explicit_and_close_cleans_it(tmp_path: Path) -> None:
    source_bytes = _source_bytes([_row()])
    _, _, evidence = _convert(tmp_path, source_bytes)
    copied = tmp_path / "task-6-source-copy.csv"

    copied_evidence = evidence.copy_source_snapshot_to(copied)

    assert not hasattr(evidence, "source_snapshot_path")
    assert copied.read_bytes() == source_bytes
    assert copied_evidence.file_size == len(source_bytes)
    assert copied_evidence.sha256 == hashlib.sha256(source_bytes).hexdigest()
    evidence.close()
    assert not list((tmp_path / "candidate").glob(".cardbi-source-evidence-*"))
    with pytest.raises(CsvConversionError) as exc_info:
        evidence.copy_source_snapshot_to(tmp_path / "after-close.csv")
    assert exc_info.value.code is CsvConversionErrorCode.SOURCE_UNAVAILABLE


def test_success_retains_canonical_bytes_without_a_public_backing_path(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    staging_root = tmp_path / "candidate"
    source.write_bytes(_source_bytes([_row()]))

    evidence = encoding.canonicalize_smartbi_csv(
        source,
        CARD_ORDER2_COLUMNS,
        1,
        private_candidate_root=staging_root,
    )

    assert not (staging_root / "data.csv").exists()
    assert not hasattr(evidence, "canonical_path")
    assert not hasattr(evidence, "canonical_snapshot_path")
    assert not hasattr(evidence, "canonical_stream")
    assert not hasattr(evidence, "canonical_handle")
    assert not [entry for entry in staging_root.iterdir() if entry.is_file()]
    evidence.close()
    evidence.close()


def test_after_return_parent_rename_cannot_move_or_invalidate_canonical_evidence(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.csv"
    staging_root = tmp_path / "candidate"
    moved_root = tmp_path / "moved-candidate"
    source_bytes = _source_bytes([_row(**{"商户名称": "retained"})])
    source.write_bytes(source_bytes)

    evidence = encoding.canonicalize_smartbi_csv(
        source,
        CARD_ORDER2_COLUMNS,
        1,
        private_candidate_root=staging_root,
    )
    expected_canonical_size = evidence.canonical_file_size
    expected_canonical_digest = evidence.canonical_sha256

    try:
        staging_root.replace(moved_root)
    except OSError:
        if os.name != "nt":
            raise
        moved_root = staging_root
    canonical_copy = tmp_path / "published" / "data.csv"
    canonical_copy.parent.mkdir()
    copied = evidence.copy_canonical_to(canonical_copy)
    source_copy = tmp_path / "published" / "source.csv"
    copied_source = evidence.copy_source_snapshot_to(source_copy)

    assert not (moved_root / "data.csv").exists()
    assert copied.file_size == expected_canonical_size
    assert copied.sha256 == expected_canonical_digest
    assert hashlib.sha256(canonical_copy.read_bytes()).hexdigest() == expected_canonical_digest
    assert copied_source.file_size == len(source_bytes)
    assert source_copy.read_bytes() == source_bytes
    evidence.close()


def test_canonical_copy_collision_preserves_existing_file(tmp_path: Path) -> None:
    _, _, evidence = _convert(tmp_path, _source_bytes([_row()]))
    destination = tmp_path / "published.csv"
    destination.write_bytes(b"keep")

    with pytest.raises(CsvConversionError) as exc_info:
        evidence.copy_canonical_to(destination)

    assert exc_info.value.code is CsvConversionErrorCode.OUTPUT_COLLISION
    assert destination.read_bytes() == b"keep"
    evidence.close()


def test_canonical_copy_revalidates_retained_bytes_and_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path, _source_bytes([_row()]))
    original_hash = encoding._hash_stream
    calls = 0

    def corrupt_retained_verification(stream: object) -> tuple[int, str]:
        nonlocal calls
        size, digest = original_hash(stream)  # type: ignore[arg-type]
        calls += 1
        return (size, "0" * 64) if calls == 1 else (size, digest)

    monkeypatch.setattr(encoding, "_hash_stream", corrupt_retained_verification)
    destination = tmp_path / "canonical-copy.csv"
    with pytest.raises(CsvConversionError) as exc_info:
        evidence.copy_canonical_to(destination)

    assert exc_info.value.code is CsvConversionErrorCode.SOURCE_CHANGED
    assert not destination.exists()
    evidence.close()
    with pytest.raises(CsvConversionError) as closed_info:
        evidence.copy_canonical_to(destination)
    assert closed_info.value.code is CsvConversionErrorCode.SOURCE_UNAVAILABLE


@pytest.mark.parametrize("failure", ["write", "flush", "fsync", "hash", "publish"])
def test_canonical_copy_faults_leave_no_staging_or_final_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path, _source_bytes([_row()]))
    destination = tmp_path / "copy-root" / "canonical.csv"
    destination.parent.mkdir()
    if failure == "write":
        monkeypatch.setattr(
            encoding,
            "_copy_snapshot_bytes",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(failure)),
        )
    elif failure == "flush":
        monkeypatch.setattr(
            encoding,
            "_flush_copy",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(failure)),
        )
    elif failure == "fsync":
        monkeypatch.setattr(encoding.os, "fsync", lambda *_args: (_ for _ in ()).throw(OSError()))
    elif failure == "hash":
        monkeypatch.setattr(
            encoding,
            "_verify_copy",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
            ),
        )
    else:
        monkeypatch.setattr(
            encoding,
            "_atomic_publish_no_replace",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()),
        )

    with pytest.raises(CsvConversionError) as exc_info:
        evidence.copy_canonical_to(destination)

    assert not destination.exists()
    temps = list(destination.parent.glob(".cardbi-copy-*"))
    assert len(temps) == 1
    assert exc_info.value.orphan is not None
    evidence.close()


@pytest.mark.parametrize("copy_kind", ["source", "canonical"])
def test_replacement_between_publish_and_rollback_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_kind: str
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path / copy_kind, _source_bytes([_row()]))
    destination = tmp_path / f"published-{copy_kind}.csv"
    replacement = b"unrelated replacement"

    def replace_then_fail(_parent: object) -> None:
        displaced = tmp_path / f"displaced-{copy_kind}.csv"
        destination.replace(displaced)
        destination.write_bytes(replacement)
        raise OSError("injected post-publication failure")

    monkeypatch.setattr(encoding, "_sync_directory", replace_then_fail)
    copy = evidence.copy_source_snapshot_to if copy_kind == "source" else evidence.copy_canonical_to

    with pytest.raises(CsvConversionError) as exc_info:
        copy(destination)

    assert exc_info.value.code is CsvConversionErrorCode.PUBLICATION_INDETERMINATE
    assert destination.read_bytes() == replacement
    assert (tmp_path / f"displaced-{copy_kind}.csv").exists()
    evidence.close()


@pytest.mark.parametrize("copy_kind", ["source", "canonical"])
def test_post_publish_uncertainty_preserves_exact_artifact_for_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_kind: str
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path / copy_kind, _source_bytes([_row()]))
    destination = tmp_path / f"published-{copy_kind}.csv"
    copy = evidence.copy_source_snapshot_to if copy_kind == "source" else evidence.copy_canonical_to
    original_sync = encoding._sync_directory

    monkeypatch.setattr(
        encoding,
        "_sync_directory",
        lambda _parent: (_ for _ in ()).throw(OSError("injected uncertain sync")),
    )
    with pytest.raises(CsvConversionError) as exc_info:
        copy(destination)

    assert exc_info.value.code is CsvConversionErrorCode.PUBLICATION_INDETERMINATE
    assert destination.exists()

    monkeypatch.setattr(encoding, "_sync_directory", original_sync)
    recovered = copy(destination)

    assert recovered.sha256 == (
        evidence.source_sha256 if copy_kind == "source" else evidence.canonical_sha256
    )
    assert not list(tmp_path.glob(".cardbi-copy-*"))
    evidence.close()


@pytest.mark.parametrize("copy_kind", ["source", "canonical"])
def test_atomic_copy_commit_then_disappear_is_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_kind: str
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path / copy_kind, _source_bytes([_row()]))
    destination = tmp_path / f"published-{copy_kind}.csv"
    displaced = tmp_path / f"displaced-{copy_kind}.csv"
    original_publish = encoding._atomic_publish_no_replace

    def commit_disappear_then_error(temp_path: Path, output: Path, parent: object) -> None:
        original_publish(temp_path, output, parent)  # type: ignore[arg-type]
        output.replace(displaced)
        raise OSError("injected unknown copy outcome")

    monkeypatch.setattr(encoding, "_atomic_publish_no_replace", commit_disappear_then_error)
    copy = evidence.copy_source_snapshot_to if copy_kind == "source" else evidence.copy_canonical_to
    with pytest.raises(CsvConversionError) as exc_info:
        copy(destination)

    assert exc_info.value.code is CsvConversionErrorCode.PUBLICATION_INDETERMINATE
    assert displaced.exists()
    evidence.close()


def test_replaced_copy_temp_is_preserved_during_failed_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path, _source_bytes([_row()]))
    destination = tmp_path / "published.csv"
    replacement = b"unrelated temp replacement"

    def replace_temp_then_fail(temp_path: Path, _output: Path, _parent: object) -> None:
        displaced = tmp_path / "owned-temp"
        temp_path.replace(displaced)
        temp_path.write_bytes(replacement)
        raise OSError("injected publication failure")

    monkeypatch.setattr(encoding, "_atomic_publish_no_replace", replace_temp_then_fail)
    with pytest.raises(CsvConversionError) as exc_info:
        evidence.copy_source_snapshot_to(destination)

    assert exc_info.value.code is CsvConversionErrorCode.PUBLICATION_INDETERMINATE
    assert next(tmp_path.glob(".cardbi-copy-*")).read_bytes() == replacement
    evidence.close()


def test_repeated_copy_revalidates_retained_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path, _source_bytes([_row()]))
    first = evidence.copy_source_snapshot_to(tmp_path / "first.csv")
    original_hash = encoding._hash_stream
    calls = 0

    def corrupt_second_verification(stream: object) -> tuple[int, str]:
        nonlocal calls
        size, digest = original_hash(stream)  # type: ignore[arg-type]
        calls += 1
        return (size, "0" * 64) if calls == 1 else (size, digest)

    monkeypatch.setattr(encoding, "_hash_stream", corrupt_second_verification)

    with pytest.raises(CsvConversionError) as exc_info:
        evidence.copy_source_snapshot_to(tmp_path / "second.csv")

    assert first.sha256 == evidence.source_sha256
    assert exc_info.value.code is CsvConversionErrorCode.SOURCE_CHANGED
    assert not (tmp_path / "second.csv").exists()
    evidence.close()


@pytest.mark.parametrize("failure", ["write", "flush", "fsync", "hash", "publish"])
def test_copy_faults_leave_no_staging_or_final_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path, _source_bytes([_row()]))
    destination = tmp_path / "copy-root" / "source.csv"
    destination.parent.mkdir()
    if failure == "write":
        monkeypatch.setattr(
            encoding,
            "_copy_snapshot_bytes",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(failure)),
        )
    elif failure == "flush":
        monkeypatch.setattr(
            encoding,
            "_flush_copy",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(failure)),
        )
    elif failure == "fsync":
        monkeypatch.setattr(encoding.os, "fsync", lambda *_args: (_ for _ in ()).throw(OSError()))
    elif failure == "hash":
        monkeypatch.setattr(
            encoding,
            "_verify_copy",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                CsvConversionError(CsvConversionErrorCode.SOURCE_CHANGED)
            ),
        )
    else:
        monkeypatch.setattr(
            encoding,
            "_atomic_publish_no_replace",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()),
        )

    with pytest.raises(CsvConversionError) as exc_info:
        evidence.copy_source_snapshot_to(destination)

    assert not destination.exists()
    temps = list(destination.parent.glob(".cardbi-copy-*"))
    assert len(temps) == 1
    assert exc_info.value.orphan is not None
    evidence.close()


def test_precommit_copy_name_replacement_is_never_moved_or_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    _, _, evidence = _convert(tmp_path, _source_bytes([_row()]))
    replacement = b"unrelated replacement"

    def replace_then_fail(*_args: object) -> None:
        temp = next(tmp_path.glob(".cardbi-copy-*"))
        temp.replace(tmp_path / "owned-temp-displaced")
        temp.write_bytes(replacement)
        raise OSError("injected verification failure")

    monkeypatch.setattr(encoding, "_verify_copy", replace_then_fail)
    with pytest.raises(CsvConversionError) as exc_info:
        evidence.copy_source_snapshot_to(tmp_path / "published.csv")

    temp = next(tmp_path.glob(".cardbi-copy-*"))
    assert temp.read_bytes() == replacement
    assert (tmp_path / "owned-temp-displaced").exists()
    assert exc_info.value.orphan is not None
    evidence.close()


def test_conversion_success_has_no_publication_cleanup_boundary(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    output_root = tmp_path / "candidate"
    output = output_root / "data.csv"
    source.write_bytes(_source_bytes([_row()]))
    evidence = encoding.canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=output_root
    )

    assert not output.exists()
    if os.name != "nt":
        assert not list(output_root.glob(".cardbi-canonical-evidence-*"))
    evidence.close()
    assert not list(output_root.glob(".cardbi-canonical-evidence-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows mandatory directory sharing protocol")
def test_returned_evidence_retains_output_parent_guard_until_closed(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    output_root = tmp_path / "candidate"
    moved = tmp_path / "moved-candidate"
    source.write_bytes(_source_bytes([_row()]))

    evidence = encoding.canonicalize_smartbi_csv(
        source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=output_root
    )

    with pytest.raises(OSError):
        output_root.replace(moved)
    evidence.close()
    output_root.replace(moved)
    assert not (moved / "data.csv").exists()


def test_output_parent_cannot_escape_approved_root_during_publication(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    approved = tmp_path / "approved"
    output_root = approved / "candidate"
    escaped = tmp_path / "escaped"
    approved.mkdir()
    source.write_bytes(_source_bytes([_row(**{"商户名称": "x" * 200_000})]))
    rename_denied: list[OSError] = []

    def rename_parent() -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not list(output_root.glob(".cardbi-canonical-*")):
            time.sleep(0.001)
        try:
            output_root.replace(escaped)
        except OSError as error:
            rename_denied.append(error)

    thread = threading.Thread(target=rename_parent)
    thread.start()
    try:
        evidence = encoding.canonicalize_smartbi_csv(
            source, CARD_ORDER2_COLUMNS, 1, private_candidate_root=output_root
        )
    except CsvConversionError:
        evidence = None
    thread.join(5)

    assert rename_denied or evidence is None
    assert not (escaped / "data.csv").exists()
    if evidence is not None:
        copied = tmp_path / "copied.csv"
        evidence.copy_canonical_to(copied)
        assert hashlib.sha256(copied.read_bytes()).hexdigest() == evidence.canonical_sha256
        evidence.close()


def test_wide_row_is_rejected_before_unbounded_csv_materialization(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    output = tmp_path / "candidate" / "data.csv"
    source.write_bytes(_source_bytes([]) + (("x," * 200_000) + "x\n").encode("gb18030"))
    limits = CsvConversionLimits(
        max_source_bytes=1_000_000,
        max_field_chars=32,
        max_record_chars=1_000,
        max_record_bytes=2_000,
        max_columns=29,
        max_canonical_bytes=1_000_000,
    )

    tracemalloc.start()
    try:
        with pytest.raises(CsvConversionError) as exc_info:
            encoding.canonicalize_smartbi_csv(
                source,
                CARD_ORDER2_COLUMNS,
                1,
                limits=limits,
                private_candidate_root=tmp_path / "candidate",
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert exc_info.value.code in {
        CsvConversionErrorCode.RECORD_TOO_LARGE,
        CsvConversionErrorCode.TOO_MANY_COLUMNS,
    }
    assert peak < 1_000_000
    assert not output.exists()


def test_canonical_output_byte_bound_fails_without_visible_output(tmp_path: Path) -> None:
    limits = CsvConversionLimits(max_canonical_bytes=32)

    with pytest.raises(CsvConversionError) as exc_info:
        _convert(tmp_path, _source_bytes([_row()]), limits=limits)

    assert exc_info.value.code is CsvConversionErrorCode.OUTPUT_TOO_LARGE
    assert not (tmp_path / "candidate" / "data.csv").exists()


@pytest.mark.parametrize("failure", ["decode", "open", "publish"])
def test_full_tracebacks_do_not_disclose_sensitive_boundary_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import cardbi.connector.smartbi.encoding as encoding

    secret = SYNTHETIC_CREDENTIAL
    source = tmp_path / f"{secret}-source.csv"
    output = tmp_path / "candidate" / f"{secret}-output.csv"
    source.write_bytes(b"\xff\xff\xff" if failure == "decode" else _source_bytes([_row()]))
    if failure == "open":
        monkeypatch.setattr(
            encoding,
            "_open_guarded_source",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(f"denied {secret}")),
        )
    caught: CsvConversionError | None = None
    try:
        evidence = encoding.canonicalize_smartbi_csv(
            source,
            CARD_ORDER2_COLUMNS,
            1,
            private_candidate_root=tmp_path / "candidate",
        )
        if failure == "publish":
            (tmp_path / "copy").mkdir()
            monkeypatch.setattr(
                encoding,
                "_atomic_publish_no_replace",
                lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(f"link {secret}")),
            )
            evidence.copy_canonical_to(tmp_path / "copy" / "data.csv")
    except CsvConversionError as error:
        caught = error
        rendered = "".join(traceback.format_exception(error))
    else:
        pytest.fail("conversion unexpectedly succeeded")

    assert caught is not None
    if failure == "open":
        assert caught.code is CsvConversionErrorCode.SOURCE_UNAVAILABLE
    assert caught.__cause__ is None
    assert caught.__context__ is None or caught.__suppress_context__
    assert secret not in rendered
    assert str(tmp_path) not in rendered
    assert ".cardbi-canonical-" not in rendered
    assert not output.exists()
