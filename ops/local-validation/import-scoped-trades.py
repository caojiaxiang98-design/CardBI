"""Validate a scoped SmartBI trade export and commit it to CardBI development MySQL."""
import argparse
import csv
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from sqlalchemy import MetaData, Table, and_, create_engine, delete, func, insert, select
from cardbi.contracts.source_security import contains_prohibited_pan, parse_transaction_wall_time
from scoped_source_reconcile import (
    collection_configuration, collection_progress, reconcile_additive_fields, scoped_database_url,
)
from verified_source_fields import parse_issuer_fields

EXTRA_AMOUNTS = ("surcharge_amount", "tip_amount", "vat_amount", "withholding_tax_amount")
ADDITIVE_FIELDS = ("channel_product_type", "trade_scenario", "upstream_card_processor", *EXTRA_AMOUNTS)


def normalize_channel(value: str | None) -> str | None:
    if value is None:
        return None
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.0+)?", value):
        raise ValueError("Invalid payment channel ID")
    return str(int(Decimal(value.replace(",", ""))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("day")
    parser.add_argument("institution")
    parser.add_argument("channel")
    parser.add_argument("source_total", type=int)
    parser.add_argument("--profile", choices=("overseas_card_transactions", "card_orders"),
                        default="overseas_card_transactions")
    parser.add_argument("--replace-expected-count", type=int)
    parser.add_argument("--merchant-id")
    args = parser.parse_args()
    collection_progress("validate")
    config = collection_configuration()
    profile = config["source_profiles"][args.profile]
    order2 = args.profile == "card_orders"
    issuer_config = config.get("metadata_verified_sources", {}).get("mpgs_issuer_fields", {})
    issuer_enabled = (not order2 and issuer_config.get("ingestion_enabled") is True
                      and args.institution == issuer_config.get("sample_scope", {}).get("institution_id")
                      and args.channel == issuer_config.get("sample_scope", {}).get("payment_channel_id"))
    if issuer_enabled and issuer_config.get("view_id") != profile["view_id"]:
        raise ValueError("Issuer configuration source differs from transaction source")
    issuer_fields = ("issuer_name", "issuer_country_code") if issuer_enabled else ()
    issuer_quality = {name: Counter(dict.fromkeys(("missing_key", "null", "blank", "value"), 0))
                      for name in issuer_fields}
    fields = {**profile["fields"]}
    for key, column in {
        "trade_status_code": "source_status_code",
        "reversal_flag": "reversal_flag_raw",
        "trade_time": "trade_time_source",
    }.items():
        if key in fields:
            fields[column] = fields.pop(key)

    records = {}
    traces = set()
    totals = Counter()
    nulls = Counter(dict.fromkeys((*fields, *issuer_fields), 0))
    zeroes = Counter(dict.fromkeys(
        (key for key in ("trade_amount", "merchandise_amount", "three_ds_fee", *EXTRA_AMOUNTS)
         if key in fields), 0
    ))
    parsed = 0
    with args.csv.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not set(fields.values()) <= set(reader.fieldnames or ()):
            raise ValueError("Missing mapped CSV columns")
        if issuer_enabled and issuer_config["source_csv_header"] not in (reader.fieldnames or ()):
            raise ValueError("Missing issuer source CSV column")
        for parsed, raw in enumerate(reader, 1):
            if None in raw or any(value is None for value in raw.values()):
                raise ValueError("Malformed CSV row")
            row = {key: raw[header].strip() or None for key, header in fields.items()}
            if row["institution_id"] != args.institution:
                raise ValueError("Export contains an out-of-scope row")
            if args.merchant_id and row["merchant_id"] != args.merchant_id:
                raise ValueError("Export contains an out-of-scope merchant row")
            if order2:
                if contains_prohibited_pan(raw.get("卡号", "")):
                    raise ValueError("Export contains a prohibited card number")
                timestamp = parse_transaction_wall_time(row["trade_time_source"] or "")
                if timestamp is None:
                    raise ValueError("Invalid order2 transaction timestamp")
                row["business_date"] = timestamp.date().isoformat()
                row["payment_channel_id_raw"] = row["payment_channel_id"]
                row["payment_channel_id"] = normalize_channel(row["payment_channel_id"])
                row["trade_hour"] = timestamp.hour
            else:
                timestamp = datetime.fromisoformat(row["trade_time_source"])
                if row["payment_channel_id"] != args.channel:
                    raise ValueError("Export contains an out-of-scope row")
            if row["business_date"] != args.day:
                raise ValueError("Export contains an out-of-scope row")
            if timestamp.date().isoformat() != args.day:
                raise ValueError("Transaction timestamp is outside the requested day")
            trace = row["system_trace_no"]
            if not trace:
                raise ValueError("Missing system trace number")
            if trace in traces:
                raise ValueError("Repeated transaction identities prevent completeness verification")
            traces.add(trace)
            if row["payment_channel_id"] != args.channel:
                continue
            if issuer_enabled:
                additions, quality = parse_issuer_fields(raw[issuer_config["source_csv_header"]])
                row.update(additions)
                for name, state in quality.items():
                    issuer_quality[name][state] += 1
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            row["trade_time_utc"] = timestamp.astimezone(UTC).replace(tzinfo=None)
            if row["trade_hour"] is not None:
                row["trade_hour"] = int(row["trade_hour"])
                if not 0 <= row["trade_hour"] <= 23:
                    raise ValueError("Invalid hour")
            if not row["currency"] or not re.fullmatch(r"[A-Z]{3}", row["currency"]):
                raise ValueError("Invalid currency")
            if row.get("bin6") is not None and not re.fullmatch(r"[0-9]{6}", row["bin6"]):
                raise ValueError("Invalid BIN6")
            for field in zeroes:
                if row[field] is not None:
                    amount = Decimal(row[field].replace(",", ""))
                    if not amount.is_finite() or abs(amount) >= 10**22 or amount != round(amount, 2):
                        raise ValueError("Invalid amount precision or range")
                    row[field] = round(amount, 2)
            for field in ("payment_response_description", "risk_response_description"):
                if row[field]:
                    row[field] = re.sub(r"(?<!\d)(?:\d[ -]?){12,19}\d(?!\d)", "[redacted]", row[field])
            row["trade_status_raw"] = row["trade_status"]
            row["trade_type_raw"] = row["trade_type"]
            row["card_type_raw"] = row["card_type"]
            fingerprint = hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).digest()
            for field in nulls:
                nulls[field] += row[field] is None
            for field in zeroes:
                zeroes[field] += row[field] == 0
            if row["trade_amount"] is not None:
                totals[row["currency"]] += row["trade_amount"]
            records[trace] = dict(row, row_hash=fingerprint, source_row_number=parsed)

    if parsed != args.source_total:
        raise ValueError("Source total differs from parsed row count")
    if not records:
        print(json.dumps({"status": "no_records", "source_rows": parsed, "scoped_rows": 0,
                          "duplicates": 0, "null_counts": None, "numeric_zero_counts": None}))
        return

    collection_progress("persist")
    engine = create_engine(scoped_database_url(), hide_parameters=True, connect_args={"connect_timeout": 5})
    enriched = 0
    inserted = 0
    with engine.begin() as connection:
        metadata = MetaData()
        batch = Table("ingestion_batch", metadata, autoload_with=connection)
        fact = Table("ods_card_transaction_version", metadata, autoload_with=connection)
        identity = (
            batch.c.source_resource_id == profile["view_id"],
            batch.c.institution_id == args.institution,
            batch.c.business_date == args.day,
        )
        batch_id = connection.execute(select(batch.c.batch_id).where(*identity).with_for_update()).scalar_one_or_none()
        if batch_id is None:
            if args.replace_expected_count is not None:
                raise ValueError("Replacement requires an existing batch")
            now = datetime.now(UTC).replace(tzinfo=None)
            result = connection.execute(insert(batch).values(
                source_resource_id=profile["view_id"], institution_id=args.institution,
                business_date=args.day, status="committed", created_at_utc=now, updated_at_utc=now,
            ))
            batch_id = result.inserted_primary_key[0]
        scope = (fact.c.batch_id == batch_id, fact.c.payment_channel_id == args.channel)
        if args.merchant_id:
            scope += (fact.c.merchant_id == args.merchant_id,)
        existing = dict(connection.execute(
            select(fact.c.system_trace_no, fact.c.row_hash).where(*scope)
        ).tuples().all())
        expected = {trace: row["row_hash"] for trace, row in records.items()}
        if existing != expected and args.replace_expected_count is not None:
            existing_count = connection.execute(
                select(func.count()).select_from(fact).where(*scope)
            ).scalar_one()
            if existing_count != args.replace_expected_count:
                raise ValueError("Existing scope row count differs from expected replacement count")
            connection.execute(delete(fact).where(*scope))
            existing = {}
        elif existing and existing != expected:
            columns = [name for name in next(iter(records.values()))
                       if name not in ("row_hash", "source_row_number")]
            stored = {
                row["system_trace_no"]: dict(row)
                for row in connection.execute(select(*(fact.c[name] for name in columns)).where(*scope)).mappings()
            }
            comparable = {
                trace: dict({name: row[name] for name in columns},
                            business_date=date.fromisoformat(row["business_date"]))
                for trace, row in records.items()
            }
            if stored != comparable:
                raise ValueError("Existing scope differs from validated input")
        if not existing:
            connection.execute(insert(fact), [dict(record, batch_id=batch_id) for record in records.values()])
            inserted = len(records)
        if existing == expected and not order2:
            enriched = reconcile_additive_fields(connection, fact, and_(*scope),
                                                 records.values(), (*ADDITIVE_FIELDS, *issuer_fields))
        count = connection.execute(select(func.count()).select_from(fact).where(*scope)).scalar_one()
        amount = dict(connection.execute(
            select(fact.c.currency, func.sum(fact.c.trade_amount)).where(*scope, fact.c.trade_amount.is_not(None))
            .group_by(fact.c.currency)
        ).tuples().all())
        if count != len(records) or amount != dict(totals):
            raise ValueError("Database reconciliation failed")
    with engine.connect() as connection:
        count = connection.execute(select(func.count()).select_from(fact).where(*scope)).scalar_one()
        if count != len(records):
            raise ValueError("Post-commit reconciliation failed")
    print(json.dumps({
        "channel": args.channel, "batch_id": batch_id, "source_rows": parsed,
        "duplicates": 0, "scoped_rows": len(records), "database_rows": count, "amount_by_currency": amount,
        "inserted_rows": inserted, "existing_rows": count - inserted,
        "enriched_rows": enriched,
        "null_counts": nulls, "numeric_zero_counts": zeroes,
        "field_quality_counts": issuer_quality,
        "sha256": hashlib.sha256(args.csv.read_bytes()).hexdigest(),
    }, default=str))


if __name__ == "__main__":
    main()
