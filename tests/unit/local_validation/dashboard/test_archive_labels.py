"""Business headings must remain readable outside the technical lineage panel."""

from dataclasses import replace
from html.parser import HTMLParser

from cardbi.local_validation.dashboard.archive_rendering import render_dashboard_archive
from cardbi.local_validation.dashboard.table_contracts import DashboardTable, DashboardTableRow
from tests.unit.local_validation.dashboard.test_archive_rendering import synthetic_view, IDS


class Headings(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = 0
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in {"h3", "th"}:
            self.active += 1

    def handle_endtag(self, tag):
        if tag in {"h3", "th"}:
            self.active -= 1

    def handle_data(self, data):
        if self.active:
            self.text.append(data)


def test_archive_business_headings_use_readable_names_not_internal_ids():
    view = synthetic_view()
    evidence = view.chapters[0].modules[0].rows[0]
    table = DashboardTable(
        "synthetic-table",
        "summary",
        ("institution_id", "merchant_id"),
        (DashboardTableRow(evidence.window, ("100570000001", "000 MID"), evidence.metrics),),
    )
    html = render_dashboard_archive(replace(view, tables=(table,))).decode()
    parser = Headings()
    parser.feed(html)
    text = " ".join(parser.text)
    assert all(identity not in text for identity in IDS)
    assert "institution_id" not in text and "merchant_id" not in text
    assert "日度交易趋势" in text and "商户号" in text and "机构编号" in text
    assert "<title>日度交易趋势</title>" in html
    assert view.snapshot_id in html and view.query_sha256 in html
