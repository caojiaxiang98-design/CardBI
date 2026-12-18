"""Closed ordinary-column archive query/metadata mapping; no artifact bytes."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

from cardbi.contracts.report_input import SafeCode, SnapshotContractError, _reject
from cardbi.local_validation.contracts import LocalErrorCode, LocalMerchantKey
from cardbi.local_validation.report_artifacts import (
    DASHBOARD_HTML_KIND,
    LocalReportArtifactMetadata,
)
from .archive_contracts import ArchiveRecord, ArchiveReceiptRef, RenderSpec
from .contracts import DashboardQuery, DashboardSelection, query_sha256
from .dataset_contracts import content_digest
from .dataset_mapping import text, number, instant, optional_text, scope_from_rows
from .publication_contracts import scope_digest
from .query_contracts import DIMENSIONS

Row = Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ArchiveEncoded:
    header: dict[str, object]
    institutions: tuple[dict[str, object], ...]
    filters: tuple[dict[str, object], ...]


def mutable_values(row: ArchiveRecord) -> dict[str, object]:
    return dict(
        state=row.state,
        lease_owner=row.owner,
        lease_generation=row.fence,
        lease_expires_at_utc=row.lease_expires_at,
        safe_error=None if row.safe_error is None else row.safe_error.value,
        view_sha256=row.view_sha256,
        artifact_id=None if row.html is None else row.html.artifact_id,
        artifact_sha256=None if row.html is None else row.html.content_sha256,
        byte_count=None if row.html is None else row.html.size_bytes,
        receipt_id=None if row.receipt is None else row.receipt.artifact_id,
        receipt_sha256=None if row.receipt is None else row.receipt.content_sha256,
    )


def encode_request(row: ArchiveRecord) -> ArchiveEncoded:
    row.__post_init__()
    scope = row.query.selection.scope
    filters: list[dict[str, object]] = []
    for dimension in DIMENSIONS:
        for ordinal, value in enumerate(getattr(row.query.selection, dimension)):
            merchant = isinstance(value, LocalMerchantKey)
            filters.append(
                dict(
                    archive_id=row.archive_id,
                    dimension=dimension,
                    ordinal=ordinal,
                    key_sha256=content_digest(
                        "cardbi.dashboard-archive-filter.v1", (dimension, value)
                    ),
                    source_value=None if merchant else value,
                    merchant_institution_id=value.institution_id if merchant else None,
                    merchant_id=value.merchant_id if merchant else None,
                )
            )
    header: dict[str, object] = dict(
        archive_id=row.archive_id,
        actor_ref=row.actor_ref,
        idempotency_key_sha256=row.key_sha256,
        payload_sha256=row.payload_sha256,
        query_sha256=query_sha256(row.query),
        dataset_sha256=row.dataset_sha256,
        snapshot_id=row.query.snapshot_id,
        scope_sha256=scope_digest(scope),
        window_start=scope.window.start,
        window_end=scope.window.end,
        comparison_start=None if scope.comparison_window is None else scope.comparison_window.start,
        comparison_end=None if scope.comparison_window is None else scope.comparison_window.end,
        institution_count=len(scope.institution_ids),
        filter_count=len(filters),
        created_at_utc=row.created_at_utc,
        expires_at_utc=row.expires_at_utc,
        renderer_version=row.render_spec.renderer_version,
        css_version=row.render_spec.css_version,
        template_sha256=row.render_spec.template_sha256,
        css_sha256=row.render_spec.css_sha256,
        chart_sha256=row.render_spec.chart_sha256,
        **mutable_values(row),
    )
    institutions: tuple[dict[str, object], ...] = tuple(
        dict(archive_id=row.archive_id, institution_id=i) for i in scope.institution_ids
    )
    return ArchiveEncoded(header, institutions, tuple(filters))


def _decode_record(
    header: Row, institution_rows: tuple[Row, ...], filter_rows: tuple[Row, ...]
) -> ArchiveRecord:
    identity = text(header, "archive_id")
    if len(institution_rows) > 2 or len(filter_rows) > 700:
        _reject(SafeCode.LIMIT_EXCEEDED)
    if (
        any(text(r, "dimension") not in DIMENSIONS for r in filter_rows)
        or len(filter_rows) != number(header, "filter_count")
        or len(institution_rows) != number(header, "institution_count")
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    institutions = tuple(sorted(text(r, "institution_id") for r in institution_rows))
    scope = scope_from_rows(header, institutions)
    selections: dict[str, tuple[str, ...] | tuple[LocalMerchantKey, ...]] = {}
    for dimension in DIMENSIONS:
        selected = tuple(
            sorted(
                (r for r in filter_rows if text(r, "dimension") == dimension),
                key=lambda r: number(r, "ordinal"),
            )
        )
        if [number(r, "ordinal") for r in selected] != list(range(len(selected))) or len(
            selected
        ) > 100:
            _reject(SafeCode.INPUT_MISMATCH)
        if dimension == "merchant_keys":
            selections[dimension] = tuple(
                LocalMerchantKey(text(r, "merchant_institution_id"), text(r, "merchant_id"))
                for r in selected
            )
        else:
            selections[dimension] = tuple(text(r, "source_value") for r in selected)

    # Explicit field shape avoids freeform downstream option/DTO authority.
    def strings(dimension: str) -> tuple[str, ...]:
        return cast(tuple[str, ...], selections[dimension])

    query = DashboardQuery(
        text(header, "snapshot_id"),
        DashboardSelection(
            scope,
            payment_channel_ids=strings("payment_channel_ids"),
            owning_channel_ids=strings("owning_channel_ids"),
            merchant_keys=cast(tuple[LocalMerchantKey, ...], selections["merchant_keys"]),
            currencies=strings("currencies"),
            card_types=strings("card_types"),
            payment_type_ids=strings("payment_type_ids"),
            three_ds_tags=strings("three_ds_tags"),
        ),
    )
    spec = RenderSpec(
        *(
            text(header, name)
            for name in (
                "renderer_version",
                "css_version",
                "template_sha256",
                "css_sha256",
                "chart_sha256",
            )
        )
    )
    created, expires = instant(header, "created_at_utc"), instant(header, "expires_at_utc")
    html = None
    if header["artifact_id"] is not None:
        artifact_id = text(header, "artifact_id")
        html = LocalReportArtifactMetadata(
            artifact_id,
            DASHBOARD_HTML_KIND,
            text(header, "actor_ref"),
            query.snapshot_id,
            "artifact-" + artifact_id,
            text(header, "artifact_sha256"),
            number(header, "byte_count"),
            created,
            created + timedelta(days=30),
        )
    elif header["artifact_sha256"] is not None or header["byte_count"] is not None:
        _reject(SafeCode.INPUT_MISMATCH)
    receipt = None
    if header["receipt_id"] is not None:
        receipt = ArchiveReceiptRef(text(header, "receipt_id"), text(header, "receipt_sha256"))
    elif header["receipt_sha256"] is not None:
        _reject(SafeCode.INPUT_MISMATCH)
    error = optional_text(header, "safe_error")
    row = ArchiveRecord(
        identity,
        text(header, "actor_ref"),
        text(header, "idempotency_key_sha256"),
        query,
        text(header, "dataset_sha256"),
        spec,
        created,
        expires,
        text(header, "state"),
        optional_text(header, "lease_owner"),
        number(header, "lease_generation"),
        None if header["lease_expires_at_utc"] is None else instant(header, "lease_expires_at_utc"),
        optional_text(header, "view_sha256"),
        html,
        receipt,
        None if error is None else LocalErrorCode(error),
    )
    row.__post_init__()
    encoded = encode_request(row)
    if (
        dict(header) != encoded.header
        or tuple(dict(r) for r in sorted(institution_rows, key=lambda r: text(r, "institution_id")))
        != encoded.institutions
        or tuple(
            dict(r)
            for r in sorted(
                filter_rows,
                key=lambda r: (DIMENSIONS.index(text(r, "dimension")), number(r, "ordinal")),
            )
        )
        != encoded.filters
    ):
        _reject(SafeCode.INPUT_MISMATCH)
    return row


def decode_record(
    header: Row, institution_rows: tuple[Row, ...], filter_rows: tuple[Row, ...]
) -> ArchiveRecord:
    try:
        return _decode_record(header, institution_rows, filter_rows)
    except SnapshotContractError:
        raise
    except ValueError, TypeError, KeyError, AttributeError, IndexError:
        _reject(SafeCode.INPUT_MISMATCH)
