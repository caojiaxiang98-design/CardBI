"""Visibly synthetic S0 fixtures; never production qualification or sample metrics."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import TYPE_CHECKING

from cardbi.contracts.batch import BatchIdentity
from cardbi.contracts.report_input import (
    BuildMode,
    DateWindow,
    DependencyVersion,
    InputSelection,
    ReportInputManifest,
    SourceTimeState,
    canonical_manifest,
)
from cardbi.contracts.report_metrics import ReportFilters, ReportRequest

if TYPE_CHECKING:
    from cardbi.persistence.mapping import PersistedCardOrderVersion

SYNTHETIC = True
CUTOFF = datetime(2020, 1, 3, tzinfo=UTC)
WINDOW = DateWindow(date(2020, 1, 1), date(2020, 1, 2))


def digest(label: str) -> str:
    return sha256(("synthetic-contract-fixture:" + label).encode()).hexdigest()


def selection(day: int = 1, institution_id: str = "000109") -> InputSelection:
    return InputSelection(
        BatchIdentity("synthetic-card-order2", institution_id, date(2020, 1, day)),
        digest(f"input:{day}:{institution_id}"),
        f"synthetic-run-{day}-{institution_id}",
        digest(f"raw:{day}:{institution_id}"),
        digest(f"accepted:{day}:{institution_id}"),
    )


def manifest(
    inputs: tuple[InputSelection, ...] | None = None,
    dependencies: tuple[DependencyVersion, ...] | None = None,
    cutoff: datetime = CUTOFF,
) -> ReportInputManifest:
    provisional = ReportInputManifest(
        "cardbi.report-input.v1",
        BuildMode.SYNTHETIC,
        inputs if inputs is not None else (selection(1), selection(2)),
        dependencies
        if dependencies is not None
        else (
            DependencyVersion("metric:terminal_consumption", "v1", digest("metric-v1")),
            DependencyVersion("mapping:response", "v1", digest("mapping-v1")),
        ),
        cutoff,
        SourceTimeState.TIMEZONE_UNCONFIRMED,
        None,
        None,
        "0" * 64,
    )
    return replace(provisional, manifest_sha256=sha256(canonical_manifest(provisional)).hexdigest())


def request() -> ReportRequest:
    return ReportRequest(
        "synthetic-report",
        WINDOW,
        None,
        ReportFilters(WINDOW, ("000109",), (), (), (), (), (), (), (), ()),
    )


def persisted_record() -> PersistedCardOrderVersion:
    # Deliberately lazy: importing the fixture module must not load infrastructure.
    from cardbi.ingestion.card_order2.models import TimePrecision, TransactionStatus
    from cardbi.persistence.mapping import PersistedCardOrderVersion

    return PersistedCardOrderVersion(
        row_version_id=digest("row"),
        row_number=1,
        candidate_key_digest=digest("key"),
        canonical_digest=digest("content"),
        source_resource_id="synthetic-card-order2",
        first_observed_run_id=selection().run_id,
        raw_sha256=selection().raw_sha256,
        transaction_time_source_text="synthetic source time",
        transaction_time_utc=datetime(2020, 1, 1, tzinfo=UTC),
        transaction_time_precision=TimePrecision.MINUTE,
        institution_id="000109",
        institution_name="synthetic institution",
        payment_channel_id="unknown",
        payment_channel_name="synthetic channel",
        payment_type_id="unknown",
        payment_type_name="synthetic payment",
        owning_channel_id="unknown",
        owning_channel_name="synthetic owner",
        merchant_id="unknown",
        merchant_name="synthetic merchant",
        transaction_type="消费",
        card_type="unknown",
        currency="PHP",
        amount_text="0.00",
        amount=Decimal("0.00"),
        status=TransactionStatus.SUCCESS,
        bin6="",
        masked_card_group="",
        amount_band="",
        three_ds_fee_text="0.00",
        three_ds_fee=Decimal("0.00"),
        three_ds_fee_tag="unknown",
        payment_response_code="unknown",
        payment_response_description="",
        risk_response_code="unknown",
        risk_response_description="",
    )
