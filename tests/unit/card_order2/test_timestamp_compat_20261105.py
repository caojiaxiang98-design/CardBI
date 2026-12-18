"""Strict source timestamp compatibility, entirely synthetic and offline."""

from datetime import UTC, datetime

import pytest

from cardbi.contracts.source_security import parse_transaction_time
from cardbi.ingestion.card_order2.models import CardOrder2Record
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.warehouse.dwd import _source_wall_time, _confirmed_utc
from tests.unit.card_order2.test_parsing import synthetic_row


@pytest.mark.parametrize(
    "text,second,precision",
    [
        ("2026/8/1 0:46", 0, "minute"),
        ("2026-08-01 00:46:37", 37, "second"),
        ("2026-08-01 00:46:00", 0, "second"),
    ],
)
def test_valid_formats_preserve_text_seconds_and_precision(text, second, precision):
    expected = datetime(2026, 7, 31, 16, 46, second, tzinfo=UTC)
    assert parse_transaction_time(text) == expected
    result = parse_card_order2_row(2, synthetic_row(**{"交易时间": text}))
    assert isinstance(result, CardOrder2Record)
    assert result.transaction_time_text == text
    assert result.raw_values == synthetic_row(**{"交易时间": text})
    assert result.transaction_time_utc == expected
    assert result.time_precision.value == precision
    wall = _source_wall_time(text)
    assert wall == datetime(2026, 8, 1, 0, 46, second)
    assert wall.tzinfo is None
    assert _confirmed_utc(wall, "Asia/Shanghai") == expected


@pytest.mark.parametrize(
    "text",
    [
        "2026-02-29 00:00:00",
        "2026-08-01 24:00:00",
        "2026-08-01 00:60:00",
        "2026-08-01 00:00:60",
        "2026-8-1 0:46:37",
        "2026-08-01 00:46",
        "2026/8/1 0:46:37",
        "2026-08-01T00:46:37",
        "2026-08-01 00:46:37Z",
        "2026-08-01 00:46:37+08:00",
        "2026-08-01 00:46:37.000",
        " 2026-08-01 00:46:37",
        "2026-08-01 00:46:37\n",
        "２０２６-０８-０１ ００:４６:３７",
        "",
    ],
)
def test_invalid_formats_fail_closed(text):
    assert parse_transaction_time(text) is None
    with pytest.raises(ValueError):
        _source_wall_time(text)


def test_leap_day_and_shanghai_gap_fold():
    assert parse_transaction_time("2024-02-29 12:34:56") is not None
    assert parse_transaction_time("1991-04-14 02:30:01") is None
    assert parse_transaction_time("1991-09-15 01:30:01") is None
