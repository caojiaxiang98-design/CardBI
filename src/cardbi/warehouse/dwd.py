"""Deterministic internal facts from fixed members; no metric or publication logic."""

from dataclasses import fields, replace
from datetime import UTC, datetime
import hashlib
import re
from zoneinfo import ZoneInfo

from cardbi.contracts.report_facts import (
    DwdFact,
    DwdResult,
    FactDimensions,
    FactLineage,
    FixedInputBundle,
    FixedInputRow,
    TransactionKind,
)
from cardbi.contracts.report_input import (
    UNKNOWN,
    SafeCode,
    SourceTimeState,
    _canonical,
    _reject,
    _wire,
)
from cardbi.contracts.source_security import parse_transaction_wall_time
from cardbi.warehouse.inputs import validate_fixed_inputs

_KINDS = {
    "消费": TransactionKind.CONSUMPTION,
    "退货": TransactionKind.RETURN,
    "退款": TransactionKind.REFUND,
    "预授权": TransactionKind.PREAUTHORIZATION,
}
_FORMATTED_ID = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.00\Z")


def _identifier(raw: str) -> str:
    """Remove grouped commas and the exact .00 suffix only; never parse as a number.

    1,017.00 becomes 1017; 0007 and 0007.00 retain their leading zeros.
    Scientific notation, masked IDs, fractions, case and Unicode stay unchanged.
    Source text remains in the immutable record. Whitespace-only IDs are unknown.
    """
    if not raw.strip():
        return UNKNOWN
    return raw[:-3].replace(",", "") if _FORMATTED_ID.fullmatch(raw) else raw


def _source_wall_time(raw: str) -> datetime:
    parsed = parse_transaction_wall_time(raw)
    if parsed is None:
        _reject(SafeCode.INVALID_TIME)
    return parsed


def _confirmed_utc(wall: datetime, zone_name: str) -> datetime:
    zone = ZoneInfo(zone_name)
    candidates = {
        utc
        for fold in (0, 1)
        for utc in (wall.replace(tzinfo=zone, fold=fold).astimezone(UTC),)
        if utc.astimezone(zone).replace(tzinfo=None) == wall
    }
    if len(candidates) != 1:
        _reject(SafeCode.INVALID_TIME)
    return candidates.pop()


def build_dwd(bundle: FixedInputBundle) -> DwdResult:
    """Collapse exact overlapping versions and retain every selected member link.

    Source hour/date describe the preserved wall-clock observation. Consumers must
    retain manifest.source_time_state and show degraded hourly capability while it
    is unconfirmed. A confirmed manifest is supplied by the later qualification
    boundary; this transform makes no qualification or publication decision.
    Merchant identity is the pair (institution_id, nonempty merchant_id) already
    present in dimensions. Unknown MID is an absence bucket, never a named entity.
    Masked groups remain internal record observations, never unique-card identities.
    """
    validate_fixed_inputs(bundle)
    members: dict[str, list[FixedInputRow]] = {}
    for row in bundle.rows:
        members.setdefault(row.record.row_version_id, []).append(row)
    facts: list[DwdFact] = []
    for row_id, selected in sorted(members.items()):
        selected.sort(key=lambda r: (r.selection.input_version_id, r.record.row_version_id))
        record = selected[0].record
        wall = _source_wall_time(record.transaction_time_source_text)
        if not record.transaction_type:
            _reject(SafeCode.UNKNOWN_DIMENSION)
        confirmed: datetime | None = None
        if bundle.manifest.source_time_state is SourceTimeState.CONFIRMED:
            zone = bundle.manifest.confirmed_source_timezone
            if zone is None:
                _reject(SafeCode.TIMEZONE_UNCONFIRMED)
            confirmed = _confirmed_utc(wall, zone)
        dimensions = FactDimensions(
            business_date=wall.date(),
            source_hour=wall.hour,
            institution_id=record.institution_id,
            payment_channel_id=_identifier(record.payment_channel_id),
            owning_channel_id=_identifier(record.owning_channel_id),
            merchant_id=_identifier(record.merchant_id),
            currency=record.currency,
            transaction_type=record.transaction_type,
            card_type=record.card_type or UNKNOWN,
            bin6=_identifier(record.bin6),
            three_ds_tag=record.three_ds_fee_tag or UNKNOWN,
            payment_type_id=_identifier(record.payment_type_id),
            response_code=record.payment_response_code or UNKNOWN,
        )
        lineage = tuple(
            FactLineage(
                r.selection.input_version_id,
                row_id,
                r.batch_id,
                r.record.first_observed_run_id,
                r.record.raw_sha256,
                r.observed_at_utc,
                r.committed_at_utc,
            )
            for r in selected
        )
        facts.append(
            DwdFact(
                record,
                dimensions,
                _KINDS.get(record.transaction_type, TransactionKind.UNKNOWN),
                confirmed,
                lineage,
            )
        )
    result = DwdResult(tuple(facts), len(facts), len(bundle.rows), "0" * 64)
    payload = {
        f.name: _wire(getattr(result, f.name)) for f in fields(result) if f.name != "facts_sha256"
    }
    digest = hashlib.sha256(
        _canonical({"domain": "cardbi.report-dwd.v1", "result": payload})
    ).hexdigest()
    return replace(result, facts_sha256=digest)
