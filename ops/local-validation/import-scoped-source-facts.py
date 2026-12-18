"""Import a date-scoped SmartBI summary, event, or wallet export."""
import argparse
from collections import Counter
import csv
from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from sqlalchemy import MetaData, Table, create_engine, func, insert, select
from scoped_source_reconcile import (
    collection_configuration, collection_progress, reconcile_additive_fields, scoped_database_url,
)
from summary_projection_collision import verify_projection_collisions
from verified_source_fields import parse_activation_source

TABLES = {
    "merchant_summary": "ods_card_merchant_summary_version",
    "chargeback_events": "ods_card_chargeback_event_version",
    "fraud_events": "ods_card_fraud_event_version",
    "wallet_daily": "ods_card_wallet_daily_version",
    "merchant": "ods_card_merchant_version",
    "mcc": "ods_card_mcc_version",
}
ZONE = ZoneInfo("Asia/Shanghai")
ADDITIVE_FIELDS = {
    "merchant_summary": ("merchant_type", "channel_name"),
    "wallet_daily": ("bill_id", "success_amount", "net_amount", "net_count"),
    "fraud_events": ("original_trade_type", "original_trade_status", "parent_merchant_id"),
}
DIMENSION_SCOPES = {
    "merchant": ("institution_id", "merchant_id", "payment_channel_id"),
    "mcc": ("mcc_id",),
}


def dimension_id(value):
    if value is None:
        return None
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.0+)?", value):
        raise ValueError("Invalid numeric dimension identifier")
    return value.split(".", 1)[0].replace(",", "")


def utc_time(value):
    if value is None:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=ZONE)
    return stamp.astimezone(UTC).replace(tzinfo=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=TABLES)
    parser.add_argument("csv", type=Path)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("source_total", type=int)
    parser.add_argument("--merchant", dest="merchant_id")
    parser.add_argument("--institution-id")
    parser.add_argument("--payment-channel-id")
    parser.add_argument("--mcc-id")
    parser.add_argument("--summary-transaction-batch", type=int)
    args = parser.parse_args()
    if args.summary_transaction_batch is not None:
        if args.profile != "merchant_summary" or args.summary_transaction_batch <= 0:
            parser.error("--summary-transaction-batch requires merchant_summary and a positive batch ID")
    collection_progress("validate")
    config = collection_configuration()
    dimension = args.profile in DIMENSION_SCOPES
    profile = (config["validated_dimensions"] if dimension or args.profile == "wallet_daily"
               else config["source_profiles"])[args.profile]
    event = args.profile.endswith("_events")
    fields = dict(profile["fields"])
    activation_config = config.get("metadata_verified_sources", {}).get("merchant_activation_field", {})
    activation_enabled = args.profile == "merchant" and activation_config.get("ingestion_enabled") is True
    if activation_enabled:
        if activation_config.get("view_id") != profile["view_id"]:
            raise ValueError("Activation configuration source differs from merchant source")
        fields["activate_time_source"] = activation_config["field_mapping"]["activate_time"]
    if "period_flag_field" in profile:
        fields["in_period_flag"] = profile["period_flag_field"]
    date_key = "event_time" if event else "business_date"
    numeric = {key for key in fields if key.endswith(("_count", "_amount")) or key in ("amount", "three_ds_fee")}
    scope_keys = DIMENSION_SCOPES.get(args.profile, ("merchant_id",) if args.profile == "wallet_daily" else ())
    requested_scope = {key: getattr(args, key) for key in
                       ("institution_id", "merchant_id", "payment_channel_id", "mcc_id")
                       if getattr(args, key) is not None}
    if set(requested_scope) != set(scope_keys) or any(not value.strip() for value in requested_scope.values()):
        parser.error("supply the explicit scope parameters for the selected source")
    for key in ("payment_channel_id", "mcc_id"):
        if key in requested_scope:
            requested_scope[key] = dimension_id(requested_scope[key])
    records = []
    parsed = 0
    seen = set()
    duplicates = 0
    nulls = Counter(dict.fromkeys(fields, 0))
    zeroes = Counter(dict.fromkeys(numeric, 0))
    with args.csv.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not set(fields.values()) <= set(reader.fieldnames or ()):
            missing = set(fields.values()) - set(reader.fieldnames or ())
            raise ValueError(f"Unmapped CSV headers: {sorted(missing)}")
        for parsed, raw in enumerate(reader, 1):
            if None in raw or any(value is None for value in raw.values()):
                raise ValueError("Malformed CSV row")
            row = {key: raw[header].strip() or None for key, header in fields.items()}
            if activation_enabled:
                row["activate_time_source"] = parse_activation_source(
                    raw[fields["activate_time_source"]] or None)
            if dimension:
                for key in ("payment_channel_id", "mcc_id"):
                    if key in row:
                        row[key] = dimension_id(row[key])
            else:
                if row[date_key] is None:
                    raise ValueError("Missing source date")
                day = datetime.fromisoformat(row[date_key]).date()
                if day != args.day or (args.profile == "merchant_summary" and row["in_period_flag"] != "1"):
                    continue
            if any(row[key] != value for key, value in requested_scope.items()):
                raise ValueError("Export contains an out-of-scope row")
            digest = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).digest()
            if digest in seen:
                duplicates += 1
            seen.add(digest)
            for key in numeric:
                if row[key] is None:
                    continue
                amount = Decimal(row[key].replace(",", ""))
                if not amount.is_finite():
                    raise ValueError("Invalid numeric field")
                if key.endswith("_count"):
                    bounds = (-2**63, 2**63) if key == "net_count" else (0, 2**64)
                    if amount != int(amount) or not bounds[0] <= amount < bounds[1]:
                        raise ValueError("Invalid count")
                    row[key] = int(amount)
                else:
                    if abs(amount) >= 10**22 or amount != round(amount, 2):
                        raise ValueError("Invalid amount precision or range")
                    row[key] = round(amount, 2)
            for key in nulls:
                nulls[key] += row[key] is None
            for key in zeroes:
                zeroes[key] += row[key] == 0
            if event:
                row["event_date"] = day
                for key in ("event_time", "original_trade_time"):
                    row[f"{key}_source"] = row.pop(key)
                    row[f"{key}_utc"] = utc_time(row[f"{key}_source"])
            elif dimension:
                row["observed_date"] = args.day
            else:
                row["business_date"] = day
            if "in_period_flag" in row:
                row["in_period_flag"] = int(row["in_period_flag"])
            records.append(dict(row, row_hash=digest, source_row_number=parsed))
    if parsed != args.source_total:
        raise ValueError(f"Source total {args.source_total} differs from parsed count {parsed}")
    if duplicates and args.summary_transaction_batch is None:
        raise ValueError(f"{duplicates} exact duplicate rows require source grain verification")
    if dimension and len(records) > 1:
        raise ValueError("Multiple source rows share the requested dimension key")
    quality = {
        "source_rows": parsed, "scoped_rows": len(records), "duplicates": duplicates,
        "null_counts": nulls if records else None,
        "zero_counts": zeroes if records else None,
        "projection_collision_rows": 0,
        "verification_policy": "not_required",
        "transaction_batch_id": None,
    }
    if not records:
        print(json.dumps(dict(quality, status="no_records")))
        return

    collection_progress("persist")
    engine = create_engine(scoped_database_url(), hide_parameters=True, connect_args={"connect_timeout": 5})
    # The legacy batch key requires a non-null scope. The source institution remains
    # nullable on the facts and is never inferred from this reserved batch value.
    if dimension:
        scope_key = json.dumps(requested_scope, sort_keys=True, separators=(",", ":"))
        batch_scope = f"@{args.profile}:{hashlib.sha256(scope_key.encode()).hexdigest()}"
    else:
        batch_scope = f"@merchant:{args.merchant_id}" if args.merchant_id else "@source-date"
    enriched = 0
    inserted = 0
    with engine.begin() as connection:
        metadata = MetaData()
        batch = Table("ingestion_batch", metadata, autoload_with=connection)
        fact = Table(TABLES[args.profile], metadata, autoload_with=connection)
        if args.summary_transaction_batch is not None:
            quality.update(verify_projection_collisions(
                connection, batch, records, transaction_batch_id=args.summary_transaction_batch,
                business_date=args.day, definition=config,
            ))
        identity = (
            batch.c.source_resource_id == profile["view_id"],
            batch.c.institution_id == batch_scope,
            batch.c.business_date == args.day,
        )
        batch_id = connection.execute(select(batch.c.batch_id).where(*identity).with_for_update()).scalar_one_or_none()
        if batch_id is None:
            now = datetime.now(UTC).replace(tzinfo=None)
            result = connection.execute(insert(batch).values(
                source_resource_id=profile["view_id"], institution_id=batch_scope,
                business_date=args.day, status="committed", created_at_utc=now, updated_at_utc=now,
            ))
            batch_id = result.inserted_primary_key[0]
        scope = fact.c.batch_id == batch_id
        existing = Counter(connection.execute(select(fact.c.row_hash).where(scope)).scalars())
        expected = Counter(row["row_hash"] for row in records)
        if existing and existing != expected:
            raise ValueError("Existing batch differs from the validated export")
        if not existing:
            connection.execute(insert(fact), [dict(row, batch_id=batch_id) for row in records])
            inserted = len(records)
        verified = Counter(connection.execute(select(fact.c.row_hash).where(scope)).scalars())
        if verified != expected:
            raise ValueError("Database reconciliation failed")
        supplemental = ADDITIVE_FIELDS.get(args.profile, ())
        if activation_enabled:
            supplemental += ("activate_time_source",)
        if supplemental:
            enriched = reconcile_additive_fields(connection, fact, scope, records, supplemental)
    with engine.connect() as connection:
        count = connection.execute(select(func.count()).select_from(fact).where(scope)).scalar_one()
        if count != len(records):
            raise ValueError("Post-commit reconciliation failed")
    print(json.dumps(dict(quality, status="committed", batch_id=batch_id, database_rows=count,
                          inserted_rows=inserted, existing_rows=count - inserted,
                          enriched_rows=enriched,
                          sha256=hashlib.sha256(args.csv.read_bytes()).hexdigest())))


if __name__ == "__main__":
    main()
