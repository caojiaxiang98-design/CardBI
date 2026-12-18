"""ADS boundary: validate and canonicalize an already assembled report model."""

from cardbi.contracts.report_models import ReportViewModel
from cardbi.reporting.view_models import canonicalize_report


def build_ads(model: ReportViewModel) -> ReportViewModel:
    if not isinstance(model, ReportViewModel):
        raise TypeError("ReportViewModel required")
    return canonicalize_report(model)
