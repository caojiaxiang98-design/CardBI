"""Labelled aggregate tables; no fact dimensions or protected card identity."""

from dataclasses import dataclass, field

from cardbi.contracts.report_input import DateWindow, SafeCode, _reject, _text
from cardbi.contracts.report_metrics import MetricValue
from cardbi.local_validation.contracts import _LocalContract

VERSION = "cardbi.dashboard-table.v1"
LABEL_FIELDS = frozenset(
    {
        "business_date",
        "institution_id",
        "merchant_id",
        "card_type",
        "payment_type_id",
        "three_ds_tag",
        "bin6",
        "response_code",
        "source_hour",
        "currency",
        "bucket_label",
        "period",
        "payment_channel_id",
        "owning_channel_id",
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardTableRow(_LocalContract):
    window: DateWindow
    labels: tuple[str, ...]
    metrics: tuple[MetricValue, ...]

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        self.window.__post_init__()
        if not self.labels or len(self.labels) > 4 or not self.metrics:
            _reject()
        for label in self.labels:
            _text(label, 255)
            if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in label):
                _reject()
        for metric in self.metrics:
            metric.__post_init__()
        keys = {(m.metric_id, m.version, m.currency) for m in self.metrics}
        if len(keys) != len(self.metrics) or len(self.metrics) > 64:
            _reject(SafeCode.DUPLICATE_INPUT)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardTable(_LocalContract):
    table_id: str
    module_id: str
    label_fields: tuple[str, ...]
    rows: tuple[DashboardTableRow, ...]
    version: str = field(default=VERSION, init=False)

    def __post_init__(self) -> None:
        _LocalContract.__post_init__(self)
        for value in (self.table_id, self.module_id):
            _text(value, 128)
            if any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in value):
                _reject(SafeCode.INVALID_ID)
        if not 1 <= len(self.label_fields) <= 4 or len(set(self.label_fields)) != len(
            self.label_fields
        ):
            _reject()
        if not set(self.label_fields) <= LABEL_FIELDS:
            _reject(SafeCode.UNAUTHORIZED)
        if len(self.rows) > 100:
            _reject(SafeCode.LIMIT_EXCEEDED)
        for row in self.rows:
            row.__post_init__()
            if len(row.labels) != len(self.label_fields):
                _reject()
