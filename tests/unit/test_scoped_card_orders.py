"""Order2 scope validation must precede the local channel filter."""
import csv
import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    ("second_institution", "second_trace", "message"),
    [
        ("wrong", "T2", "out-of-scope"),
        ("101590000109", "T1", "Repeated transaction identities"),
    ],
)
def test_order2_validates_rows_outside_selected_channel(
    tmp_path, second_institution, second_trace, message
):
    config = json.loads(
        Path("docs/operations/report-source-collection-config.json").read_text("utf-8")
    )["source_profiles"]["card_orders"]["fields"]
    path = tmp_path / "orders.csv"
    columns = list(config.values())
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for institution, trace in [
            ("101590000109", "T1"),
            (second_institution, second_trace),
        ]:
            row = dict.fromkeys(columns, "")
            row.update({
                "交易时间": "2026-08-01 12:30:40",
                "机构编号": institution,
                "系统流水号": trace,
                "支付通道id": "1,261.00",
                "商户币种": "USD",
                "交易金额": "1.00",
                "3DS费用": "0.00",
            })
            writer.writerow(row)
    result = subprocess.run(
        [sys.executable, "ops/local-validation/import-scoped-trades.py", str(path),
         "2026-08-01", "101590000109", "1388", "2", "--profile", "card_orders"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    assert message in result.stderr
