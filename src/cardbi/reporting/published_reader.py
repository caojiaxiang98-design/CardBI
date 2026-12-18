"""Bounded, authorized reads over publication-audited views only."""

from datetime import timezone
from decimal import Decimal
from typing import cast

from sqlalchemy import Engine, RowMapping, text

from cardbi.contracts.report_facts import FactDimensions, TransactionKind
from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from cardbi.contracts.report_metrics import CardGroupCell, DwsCell
from cardbi.contracts.report_models import (
    AuthorizedReadScope,
    CardGroupPage,
    DetailPage,
    DetailQuery,
    DetailRow,
)
from cardbi.ingestion.card_order2.models import TransactionStatus


_FILTERS = (
    ("institution_id", "institution_ids"),
    ("payment_channel_id", "payment_channel_ids"),
    ("owning_channel_id", "owning_channel_ids"),
    ("merchant_id", "merchant_ids"),
    ("currency", "currencies"),
    ("transaction_type", "transaction_types"),
    ("card_type", "card_types"),
    ("three_ds_tag", "three_ds_tags"),
    ("payment_type_id", "payment_type_ids"),
)


def _digest(value: str) -> bytes:
    try:
        return bytes.fromhex(value)
    except TypeError, ValueError:
        raise SnapshotContractError(SafeCode.INVALID_DIGEST) from None


def _dimensions(row: RowMapping) -> FactDimensions:
    return FactDimensions(
        business_date=row["business_date"],
        source_hour=row["source_hour"],
        institution_id=row["institution_id"],
        payment_channel_id=row["payment_channel_id"],
        owning_channel_id=row["owning_channel_id"],
        merchant_id=row["merchant_id"],
        currency=row["currency"],
        transaction_type=row["transaction_type"],
        card_type=row["card_type"],
        bin6=row["bin6"],
        three_ds_tag=row["three_ds_tag"],
        payment_type_id=row["payment_type_id"],
        response_code=row["response_code"],
    )


def _where(
    snapshot_id: str, scope: AuthorizedReadScope, query: DetailQuery
) -> tuple[str, dict[str, object]]:
    if not scope.detail_allowed or not set(query.filters.institution_ids) <= set(
        scope.institution_ids
    ):
        raise SnapshotContractError(SafeCode.UNAUTHORIZED)
    clauses = ["snapshot_id=:snapshot", "business_date BETWEEN :start_date AND :end_date"]
    parameters: dict[str, object] = {
        "snapshot": _digest(snapshot_id),
        "start_date": query.filters.window.start,
        "end_date": query.filters.window.end,
    }
    allowed_institutions = query.filters.institution_ids or scope.institution_ids
    for column, attribute in _FILTERS:
        values = (
            allowed_institutions
            if column == "institution_id"
            else getattr(query.filters, attribute)
        )
        if values:
            names = []
            for index, value in enumerate(values):
                key = f"{column}_{index}"
                names.append(f":{key}")
                parameters[key] = value
            clauses.append(f"{column} IN ({','.join(names)})")
    if query.after_fact_id is not None:
        clauses.append("fact_id>:after")
        parameters["after"] = _digest(query.after_fact_id)
    parameters["limit"] = query.page_size + 1
    return " AND ".join(clauses), parameters


class MySqlPublishedDetailReader:
    def __init__(self, engine: Engine, *, maximum_page_size: int = 500) -> None:
        if not isinstance(engine, Engine):
            raise TypeError("engine must be a SQLAlchemy Engine")
        if type(maximum_page_size) is not int or maximum_page_size < 1:
            raise ValueError("maximum_page_size must be positive")
        self._engine = engine
        self._maximum_page_size = maximum_page_size

    def _validate(self, scope: AuthorizedReadScope, query: DetailQuery) -> None:
        scope.__post_init__()
        query.__post_init__()
        if query.page_size > self._maximum_page_size:
            raise SnapshotContractError(SafeCode.LIMIT_EXCEEDED)

    def details(
        self, snapshot_id: str, scope: AuthorizedReadScope, query: DetailQuery
    ) -> DetailPage:
        self._validate(scope, query)
        where, parameters = _where(snapshot_id, scope, query)
        with self._engine.connect() as connection:
            raw = (
                connection.execute(
                    text(f"""SELECT * FROM published_transaction_detail
                WHERE {where} ORDER BY fact_id LIMIT :limit"""),
                    parameters,
                )
                .mappings()
                .all()
            )
        has_more = len(raw) > query.page_size
        raw = raw[: query.page_size]
        rows = tuple(
            DetailRow(
                fact_id=cast(bytes, item["fact_id"]).hex(),
                dimensions=_dimensions(item),
                kind=TransactionKind(item["transaction_kind"]),
                confirmed_event_utc=(
                    None
                    if item["confirmed_event_utc"] is None
                    else item["confirmed_event_utc"].replace(tzinfo=timezone.utc)
                ),
                amount=cast(Decimal, item["amount"]),
                status=TransactionStatus(item["transaction_status"]),
            )
            for item in raw
        )
        return DetailPage(
            snapshot_id, scope, query, rows, rows[-1].fact_id if has_more and rows else None
        )

    def card_groups(
        self, snapshot_id: str, scope: AuthorizedReadScope, query: DetailQuery
    ) -> CardGroupPage:
        self._validate(scope, query)
        where, parameters = _where(snapshot_id, scope, query)
        where = where.replace("fact_id>:after", "group_cell_sha256>:after")
        with self._engine.connect() as connection:
            raw = (
                connection.execute(
                    text(f"""SELECT * FROM published_card_group_observation
                WHERE {where} ORDER BY group_cell_sha256 LIMIT :limit"""),
                    parameters,
                )
                .mappings()
                .all()
            )
        has_more = len(raw) > query.page_size
        raw = raw[: query.page_size]
        rows = tuple(
            CardGroupCell(
                masked_card_group=cast(str, item["masked_card_group"]),
                cell=DwsCell(
                    dimensions=_dimensions(item),
                    success_count=cast(int, item["success_count"]),
                    failed_count=cast(int, item["failed_count"]),
                    attempt_amount=cast(Decimal, item["attempt_amount"]),
                    success_amount=cast(Decimal, item["success_amount"]),
                ),
            )
            for item in raw
        )
        next_cursor = cast(bytes, raw[-1]["group_cell_sha256"]).hex() if has_more and raw else None
        return CardGroupPage(snapshot_id, scope, query, rows, next_cursor)


__all__ = ["MySqlPublishedDetailReader"]
