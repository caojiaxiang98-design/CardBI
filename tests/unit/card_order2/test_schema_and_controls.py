from pathlib import Path

import pytest

from cardbi.ingestion.card_order2.controls import (
    SourceRowControls,
    SourceRowControlsError,
    read_source_row_controls,
)
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_COLUMNS,
    CardOrder2SchemaError,
    validate_card_order2_columns,
)


def test_exact_29_column_profile_is_accepted() -> None:
    assert len(CARD_ORDER2_COLUMNS) == 29
    validate_card_order2_columns(CARD_ORDER2_COLUMNS)


def test_reordered_or_extra_columns_are_rejected_without_echoing_names() -> None:
    reordered = (CARD_ORDER2_COLUMNS[1], CARD_ORDER2_COLUMNS[0], *CARD_ORDER2_COLUMNS[2:])
    for columns in (reordered, (*CARD_ORDER2_COLUMNS, "sensitive-extra")):
        with pytest.raises(CardOrder2SchemaError) as exc_info:
            validate_card_order2_columns(tuple(columns))
        assert str(exc_info.value) == "card_order2.v1 columns do not match"
        assert "sensitive-extra" not in str(exc_info.value)


def test_source_controls_accept_exact_nonnegative_integers(tmp_path: Path) -> None:
    path = tmp_path / "cli-result.json"
    path.write_text(
        '{"schemaVersion":"cardbi.smartbi-cli-result.v1",'
        '"rows":{"rowCount":37069,"totalRows":37069},"ignored":"safe"}',
        encoding="utf-8",
    )
    assert read_source_row_controls(path) == SourceRowControls(37069, 37069)


@pytest.mark.parametrize(
    "payload",
    [
        "{}",
        '{"schemaVersion":"wrong","rows":{"rowCount":1,"totalRows":1}}',
        '{"schemaVersion":"cardbi.smartbi-cli-result.v1"}',
        '{"schemaVersion":"cardbi.smartbi-cli-result.v1","rows":{"rowCount":1000}}',
        '{"schemaVersion":"cardbi.smartbi-cli-result.v1","rows":{"rowCount":true,"totalRows":1}}',
        '{"schemaVersion":"cardbi.smartbi-cli-result.v1","rows":{"rowCount":1,"totalRows":"1"}}',
        '{"schemaVersion":"cardbi.smartbi-cli-result.v1","rows":{"rowCount":-1,"totalRows":1}}',
        '{"schemaVersion":"cardbi.smartbi-cli-result.v1","rows":{"rowCount":2,"totalRows":1}}',
        "[]",
        "not-json",
    ],
)
def test_source_controls_fail_closed_without_echoing_payload(tmp_path: Path, payload: str) -> None:
    path = tmp_path / "cli-result.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(SourceRowControlsError) as exc_info:
        read_source_row_controls(path)
    assert str(exc_info.value) == "source row controls are invalid"
    assert payload not in str(exc_info.value)


@pytest.mark.parametrize("returned,total", [(1000, 37069), (0, 0)])
def test_source_controls_allow_complete_or_potentially_truncated_counts(
    returned: int, total: int
) -> None:
    assert SourceRowControls(returned, total).total_rows == total
