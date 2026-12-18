"""Synthetic published snapshot for web/export tests; never production evidence."""

import hashlib

from cardbi.contracts.report_input import CapabilityState, _canonical, _wire
from cardbi.contracts.report_snapshot import (
    BuildIdentity,
    FrozenSnapshot,
    PublishedReport,
    request_sha256,
)
from tests.unit.reporting.test_assembler import model


def synthetic_published_report() -> PublishedReport:
    view = model()
    identity = BuildIdentity(
        view.snapshot_id,
        view.request.report_id,
        view.manifest_sha256,
        request_sha256(view.request),
        1,
    )
    content = hashlib.sha256(
        _canonical({"domain": "cardbi.report-content.v1", "model": _wire(view)})
    ).hexdigest()
    return PublishedReport(FrozenSnapshot(identity, content, view), CapabilityState.AVAILABLE, ())


__all__ = ["synthetic_published_report"]
