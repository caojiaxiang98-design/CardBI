"""Revision 09 authored inventory contract; execution is deferred."""

import pytest

from cardbi.reporting.schema_inventory import (
    PUBLISHED_VIEWS_09,
    REPORT_ROUTINES_09,
    REPORT_TABLES_09,
    schema_contract,
)
from cardbi.warehouse.schema import REPORT_TABLES


def test_revision09_names_are_exact_and_unique() -> None:
    assert len(REPORT_TABLES_09) == 17 == len(REPORT_TABLES)
    assert tuple(table.name for table in REPORT_TABLES) == REPORT_TABLES_09
    assert len(REPORT_ROUTINES_09) == 10 == len(set(REPORT_ROUTINES_09))
    assert len(PUBLISHED_VIEWS_09) == 6 == len(set(PUBLISHED_VIEWS_09))
    assert schema_contract("20261009_09").report_tables == REPORT_TABLES_09


def test_revision08_has_no_report_objects_and_unknown_revision_fails() -> None:
    old = schema_contract("20261008_08")
    assert old.report_tables == old.report_routines == old.published_views == ()
    with pytest.raises(ValueError, match="report.schema_revision_unknown"):
        schema_contract("20261010_unknown")
