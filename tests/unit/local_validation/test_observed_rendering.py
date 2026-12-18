import pytest

from cardbi.local_validation.observed_rendering import render_observed_report


def test_review_html_escapes_payload_and_has_no_network_source() -> None:
    model = {"schema": "cardbi.observed-report", "version": "v1", "nonformal": True,
             "coverage": "unverified", "authoritative_total": None,
             "by_currency": {}, "slices": {}, "quality": {},
             "provenance": {"business_date": "2026-11-01", "institution_id": "test"},
             "chapters": [], "test": "</script><script>alert('private')</script>"}
    html = render_observed_report(model).decode()
    assert "全天完整性未核实" in html
    assert "\\u003c/script\\u003e" in html
    assert '<script src="http' not in html
    assert "renderMode:'richText'" in html
    assert "Content-Security-Policy" in html


def test_complete_coverage_cannot_enter_review_renderer() -> None:
    with pytest.raises(ValueError):
        render_observed_report({"coverage": "complete"})
