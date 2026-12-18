"""Pure source security primitives shared by ingestion and acquisition."""

from datetime import datetime, timezone
import re
from zoneinfo import ZoneInfo

_CHINA = ZoneInfo("Asia/Shanghai")
_TIME_FORMATS = (
    (re.compile(r"[0-9]{4}/[0-9]{1,2}/[0-9]{1,2} [0-9]{1,2}:[0-9]{2}"), "%Y/%m/%d %H:%M"),
    (re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}"), "%Y-%m-%d %H:%M:%S"),
)


def parse_transaction_wall_time(value: str) -> datetime | None:
    """Parse only the two source formats; retain seconds and infer no timezone."""
    for pattern, format_text in _TIME_FORMATS:
        if pattern.fullmatch(value) is not None:
            try:
                return datetime.strptime(value, format_text)
            except ValueError:
                return None
    return None


def parse_transaction_time(value: str) -> datetime | None:
    naive = parse_transaction_wall_time(value)
    if naive is None:
        return None
    candidates = {
        aware.astimezone(timezone.utc)
        for fold in (0, 1)
        for aware in (naive.replace(tzinfo=_CHINA, fold=fold),)
        if aware.astimezone(timezone.utc).astimezone(_CHINA).replace(tzinfo=None) == naive
    }
    if len(candidates) != 1:
        return None
    return candidates.pop()


def contains_prohibited_pan(card_text: str) -> bool:
    compact = re.sub(r"[ -]", "", card_text)
    if re.fullmatch(r"\d{12,19}", compact) is None:
        return False
    digits = [int(char) for char in compact]
    total = 0
    parity = len(digits) % 2
    for index, digit in enumerate(digits):
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0
