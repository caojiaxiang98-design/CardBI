"""Calculate the approved long-report sections from scoped, committed MySQL rows."""

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import re
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from cardbi.collection.planning import load_configuration
from cardbi.collection.repository import jobs, now, units
from cardbi.collection.long_report import LongReport, metric_definitions, narrative_settings
from cardbi.collection.report_metrics import (
    FAILURE, PAY_TYPES, SUCCESS, PaymentGroup, daily_change, money, percentage, result_cells, summarize_payments,
)

RULES = "cardbi.long-report.v3"
CHANNELS = {
    "1371": ("俄罗斯 QR（MTS SBP）", "101560001122"),
    "1388": ("巴林 MPGS", "101560001122"),
    "1261": ("香港 WP", "101590000109"),
    "1389": ("Sipay", "101560001122"),
    "1377": ("MTS 卡", "101560001122"),
}
snapshots = sa.Table(
    "collection_report_snapshot", sa.MetaData(),
    sa.Column("id", sa.String(32), primary_key=True),
    sa.Column("created_at", sa.DateTime(), nullable=False),
    sa.Column("payload", sa.JSON(), nullable=False),
)
def table(title: str, columns: list[str], rows: list[list[str]]) -> dict[str, Any]:
    return dict(title=title, columns=columns, rows=rows)


def chapter(id_: str, title: str, state: str, description: str, *,
            metrics: list[dict[str, str]] | None = None,
            tables: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return dict(id=id_, title=title, state=state, description=description,
                metrics=metrics or [], tables=tables or [])


def metric(label: str, value: str, detail: str) -> dict[str, str]:
    return dict(label=label, value=value, detail=detail)


def decimal_or_none(value: Any) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


class Inputs:
    """Use one read transaction to build and persist a consistent report payload."""

    def __init__(self, connection: Connection, definition: dict[str, Any], start: date,
                 end: date, currency: str | None, channel: str | None):
        self.connection = connection
        self.definition = definition
        self.start = start
        self.end = end
        self.currency = currency
        self.channel = channel
        self.manifest: dict[int, int] = {}
        self.days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        self.payments: dict[str, list[PaymentGroup]] = {}
        self.order2: dict[str, list[PaymentGroup]] = {}
        self.order2_known: dict[str, set[date]] = {}
        self.known: dict[str, set[date]] = {}
        self.fallback_days: dict[str, set[date]] = {}
        self.zero_days: dict[str, set[date]] = defaultdict(set)
        self._read_zero_records()
        for key in CHANNELS:
            if not channel or channel == key:
                self._read_payments(key)

    def source(self, profile: str) -> str:
        for key in ("source_profiles", "validated_dimensions"):
            if profile in self.definition[key]:
                return str(self.definition[key][profile]["view_id"])
        raise KeyError(profile)

    def _read_zero_records(self) -> None:
        query = sa.select(units.c.parameters, units.c.result).join(jobs).where(
            jobs.c.start_date <= self.end, jobs.c.end_date >= self.start,
            units.c.status.in_(("completed", "no_records")),
            units.c.parameters["profile"].as_string() == "overseas_card_transactions",
        )
        for params, result in self.connection.execute(query):
            channel = params.get("scope", {}).get("payment_channel_id")
            if channel not in CHANNELS or (self.channel and channel != self.channel):
                continue
            if params["scope"].get("institution_id") != CHANNELS[channel][1]:
                continue
            for entry in (result or {}).get("days", ()):
                if entry.get("status") == "no_records":
                    day = date.fromisoformat(entry.get("day") or entry["start_date"])
                    if self.start <= day <= self.end:
                        self.zero_days[channel].add(day)

    def _read_payments(self, channel: str) -> None:
        main = self.source("overseas_card_transactions")
        order2 = self.source("card_orders")
        bound = dict(start=self.start, end=self.end, institution=CHANNELS[channel][1],
                     channel=channel, main=main, order2=order2)
        rows = self.connection.execute(sa.text("""
            SELECT f.business_date, b.source_resource_id, f.batch_id, f.currency, f.trade_type,
                   f.trade_status, f.merchant_id, MAX(f.merchant_name) AS merchant_name,
                   f.payment_response_code, f.three_ds_tag_raw, f.bin6, f.card_type, f.trade_hour,
                   CASE WHEN f.trade_amount IS NULL THEN NULL
                        WHEN f.trade_amount < 10 THEN '<10'
                        WHEN f.trade_amount < 25 THEN '10–25'
                        WHEN f.trade_amount < 50 THEN '25–50'
                        WHEN f.trade_amount < 100 THEN '50–100'
                        ELSE '≥100' END AS amount_bucket,
                   COUNT(*) AS n, SUM(f.trade_amount) AS amount,
                   COUNT(f.trade_amount) AS known_amounts, MAX(f.row_version_id) AS row_version
            FROM ods_card_transaction_version f JOIN ingestion_batch b ON f.batch_id=b.batch_id
            WHERE f.institution_id=:institution AND f.payment_channel_id=:channel
              AND f.business_date BETWEEN :start AND :end AND b.status='committed'
              AND b.source_resource_id IN (:main,:order2)
            GROUP BY f.business_date,b.source_resource_id,f.batch_id,f.currency,f.trade_type,
                     f.trade_status,f.merchant_id,f.payment_response_code,f.three_ds_tag_raw,f.bin6,
                     f.card_type,f.trade_hour,amount_bucket
        """), bound).mappings().all()
        primary_days = {r["business_date"] for r in rows if r["source_resource_id"] == main}
        self.order2_known[channel] = {r['business_date'] for r in rows if r['source_resource_id'] == order2}
        self.fallback_days[channel] = {r['business_date'] for r in rows
                                       if r['source_resource_id'] == order2 and r['business_date'] not in primary_days}
        self.known[channel] = {r["business_date"] for r in rows} | self.zero_days[channel]
        primary: list[PaymentGroup] = []
        supplemental: list[PaymentGroup] = []
        for r in rows:
            self.manifest[r["batch_id"]] = max(self.manifest.get(r["batch_id"], 0), r["row_version"])
            if self.currency and self.currency != r["currency"]:
                continue
            item = PaymentGroup(r["business_date"], channel, r["currency"] or "币种缺失",
                                r["trade_type"], r["trade_status"], r["n"],
                                decimal_or_none(r["amount"]), r["known_amounts"], r["merchant_id"],
                                r["merchant_name"], r["payment_response_code"], r["three_ds_tag_raw"],
                                r["bin6"], r["card_type"],
                                str(r["trade_hour"]) if r["trade_hour"] is not None else None, r["amount_bucket"])
            if r["source_resource_id"] == order2:
                supplemental.append(item)
            if r["source_resource_id"] == main or item.day not in primary_days:
                primary.append(item)
        self.payments[channel] = primary
        self.order2[channel] = supplemental

    def status(self, channel: str) -> str:
        covered = self.known[channel]
        rows = self.payments[channel]
        if not covered:
            return "unavailable"
        if len(covered) != len(self.days) or self.fallback_days[channel]:
            return "partial"
        if not summarize_payments(rows):
            return "no_records"
        if any(r.currency == "币种缺失" or (r.status in SUCCESS and r.known_amounts != r.n)
               for r in rows if r.kind in PAY_TYPES):
            return "partial"
        return "available"

    def _summary_zero_records(self) -> dict[date, list[str]]:
        """Only durable, evidenced zero-count results can cover an empty source day."""
        query = sa.select(units.c.id, units.c.parameters, units.c.result).join(jobs).where(
            jobs.c.start_date <= self.end, jobs.c.end_date >= self.start,
            units.c.status.in_(('completed', 'no_records')),
            units.c.parameters['profile'].as_string() == 'merchant_summary')
        verified: dict[date, list[str]] = defaultdict(list)
        for unit_id, parameters, result in self.connection.execute(query):
            if parameters.get('scope'):
                continue  # A restricted zero is not proof for the global summary view.
            first, last = parameters.get('start_date'), parameters.get('end_date')
            if first != last or not first:
                continue
            try:
                day = date.fromisoformat(first)
            except (TypeError, ValueError):
                continue
            if not self.start <= day <= self.end:
                continue
            payload = result or {}
            entries = payload.get('days', []) + payload.get('collected', [])
            for entry in entries:
                proof = {**entry, **(entry.get('result') or {})}
                proof_day = proof.get('day') or proof.get('start_date')
                if (proof.get('status') == 'no_records' and type(proof.get('source_rows')) is int
                        and proof['source_rows'] == 0
                        and proof.get('evidence_ref') and proof_day == first
                        and proof.get('end_date', first) == first):
                    if unit_id not in verified[day]:
                        verified[day].append(unit_id)
        return dict(verified)

    def merchant_summary(self, channel: str) -> dict[str, Any]:
        """Read one latest committed global summary input per day, without hash dedup."""
        empty: dict[str, Any] = dict(rows=[], covered_dates=[], source_id=None)
        if self.channel and self.channel != channel:
            return empty
        if not any('merchant_summary' in self.definition[k]
                   for k in ('source_profiles', 'validated_dimensions')):
            return empty
        source = self.source('merchant_summary')
        empty['source_id'] = source
        zero_evidence = self._summary_zero_records()
        batches = self.connection.execute(sa.text('''
            SELECT b.batch_id,b.business_date,MAX(f.row_version_id) AS row_version,
                   COUNT(CASE WHEN f.business_date=b.business_date AND f.in_period_flag=1
                              THEN f.row_version_id END) AS valid_rows
            FROM ingestion_batch b LEFT JOIN ods_card_merchant_summary_version f ON f.batch_id=b.batch_id
            WHERE b.source_resource_id=:source AND b.institution_id='@source-date'
              AND b.status='committed' AND b.business_date BETWEEN :start AND :end
            GROUP BY b.batch_id,b.business_date ORDER BY b.batch_id DESC
        ''').columns(business_date=sa.Date()),
            dict(source=source, start=self.start, end=self.end)).mappings()
        selected: dict[date, int] = {}
        observed: set[date] = set()
        for r in batches:
            if r['business_date'] not in selected:
                selected[r['business_date']] = r['batch_id']
                self.manifest[r['batch_id']] = r['row_version'] or 0
                if r['valid_rows']:
                    observed.add(r['business_date'])
        # A later committed ledger entry supersedes old facts and old zero evidence.
        # Empty/unusable entries cannot silently fall back to either of them.
        zero_evidence = {day: proof for day, proof in zero_evidence.items() if day not in selected}
        empty.update(covered_dates=sorted(zero_evidence), zero_record_units={str(k): v for k, v in zero_evidence.items()})
        if not selected:
            return empty
        rows = self.connection.execute(sa.text('''
            SELECT f.business_date,f.currency,f.chargeback_count,f.chargeback_amount,
                   f.fraud_count,f.fraud_amount
            FROM ods_card_merchant_summary_version f JOIN ingestion_batch b ON b.batch_id=f.batch_id
            WHERE f.batch_id IN :batches AND f.payment_channel_id=:channel
              AND f.business_date=b.business_date AND f.business_date BETWEEN :start AND :end
              AND f.in_period_flag=1 AND (:currency IS NULL OR f.currency=:currency)
            ORDER BY f.business_date,f.currency,f.row_version_id
        ''').bindparams(sa.bindparam('batches', expanding=True)).columns(business_date=sa.Date()),
            dict(batches=list(selected.values()), channel=channel, start=self.start, end=self.end,
                 currency=self.currency)).mappings()
        return dict(rows=[dict(r) for r in rows], covered_dates=sorted(observed | zero_evidence.keys()),
                    source_id=source, zero_record_units=empty['zero_record_units'])

    def events(self, profile: str) -> list[list[str]]:
        target = {"chargeback_events": "ods_card_chargeback_event_version",
                  "fraud_events": "ods_card_fraud_event_version"}[profile]
        rows = self.connection.execute(sa.text(f"""
            SELECT f.event_date, f.currency, f.batch_id, COUNT(*) AS n, SUM(f.amount) AS amount,
                   SUM(f.amount IS NULL) AS missing, MAX(f.row_version_id) AS row_version
            FROM ingestion_batch b JOIN {target} f ON b.batch_id=f.batch_id
            WHERE b.source_resource_id=:source AND b.institution_id='@source-date'
              AND b.business_date BETWEEN :start AND :end AND b.status='committed'
              AND (:currency IS NULL OR f.currency=:currency)
            GROUP BY f.event_date,f.currency,f.batch_id ORDER BY f.event_date,f.currency
        """), dict(source=self.source(profile), start=self.start, end=self.end,
                   currency=self.currency)).mappings()
        return [[str(r["event_date"]), r["currency"] or "币种缺失", f"{r['n']:,}",
                 self._manifest_amount(r), str(r["missing"])] for r in rows]

    def _manifest_amount(self, r: Any) -> str:
        self.manifest[r["batch_id"]] = max(self.manifest.get(r["batch_id"], 0), r["row_version"])
        return money(r["amount"])

    def wallet(self, channel: str) -> list[list[str]]:
        if self.channel and self.channel != channel:
            return []
        scopes = self.definition["validated_dimensions"]["wallet_daily"]["sample_scopes"]
        pairs = {(s["institution_name"], s["payment_channel_name"]) for s in scopes
                 if s["payment_channel_id"] == channel}
        rows = self.connection.execute(sa.text("""
            SELECT f.institution_name, f.payment_channel_name, f.currency, f.wallet_type, f.batch_id,
                   SUM(f.success_count) AS success, SUM(f.refund_count) AS refunds,
                   SUM(f.success_amount) AS amount, SUM(f.success_amount IS NULL) AS missing,
                   SUM(f.net_count) AS net_count, SUM(f.net_amount) AS net_amount,
                   MAX(f.row_version_id) AS row_version
            FROM ingestion_batch b JOIN ods_card_wallet_daily_version f ON b.batch_id=f.batch_id
            WHERE b.source_resource_id=:source AND b.business_date BETWEEN :start AND :end
              AND b.status='committed' AND (:currency IS NULL OR f.currency=:currency)
            GROUP BY f.institution_name,f.payment_channel_name,f.currency,f.wallet_type,f.batch_id
        """), dict(source=self.source("wallet_daily"), start=self.start, end=self.end,
                   currency=self.currency)).mappings()
        summary: dict[tuple[str, str, str], list[Any]] = {}
        for r in rows:
            pair = r["institution_name"], r["payment_channel_name"]
            if pair not in pairs:
                continue
            self._manifest_amount(r)
            key = (pair[1], r["currency"] or "币种缺失", r["wallet_type"] or "空值")
            counts = summary.setdefault(key, [0, 0, None, 0, None, None])
            counts[0] += r["success"] or 0
            counts[1] += r["refunds"] or 0
            if r["amount"] is not None:
                counts[2] = (counts[2] or Decimal("0")) + r["amount"]
            counts[3] += r["missing"]
            for index, field in ((4, "net_count"), (5, "net_amount")):
                if r[field] is not None:
                    counts[index] = (counts[index] or 0) + r[field]
        return [[name, cur, wallet, f"{s:,}", f"{r:,}", money(a), str(m),
                 "—" if net_count is None else f"{int(net_count):,}", money(net_amount)]
                for (name, cur, wallet), (s, r, a, m, net_count, net_amount) in sorted(summary.items())]


SUMMARY_COLUMNS = ["消费", "成功", "失败", "其他状态", "成功率", "成功金额"]


def overview(inputs: Inputs, key: str, id_: str, label: str,
             comparison: Inputs | None = None) -> dict[str, Any]:
    if key not in inputs.payments:
        return chapter(id_, label, "unavailable", "当前报表筛选未包含此通道。")
    rows = inputs.payments[key]
    totals = summarize_payments(rows)
    day_groups: dict[date, list[PaymentGroup]] = defaultdict(list)
    for row in rows:
        day_groups[row.day].append(row)
    daily_rows: list[list[str]] = []
    chart_values: dict[str, list[float | None]] = {cur: [] for cur in totals}
    for day in inputs.days:
        by_currency = summarize_payments(day_groups.get(day, ()))
        for cur in totals:
            s = by_currency.get(cur)
            chart_values[cur].append(round(float(s.rate), 2) if s and s.rate is not None else None)
        if not by_currency:
            tag = "无记录" if day in inputs.known[key] else "待补"
            daily_rows.append([str(day), tag, *(["—"] * len(SUMMARY_COLUMNS))])
        for cur, s in sorted(by_currency.items()):
            daily_rows.append([str(day), cur, *result_cells(s)])
    coverage = f"{len(inputs.known[key])}/{len(inputs.days)} 个日期已有核验"
    metrics = [metric("日期覆盖", coverage, f"通道 {key}")]
    if totals:
        n = sum(s.total for s in totals.values())
        success = sum(s.success for s in totals.values())
        metrics.extend([metric("消费笔数", f"{n:,}", "PAY／消费"),
                        metric("成功率", percentage(Decimal(success) * 100 / n),
                               f"{success:,} 笔成功")])
        if len(totals) == 1:
            cur, s = next(iter(totals.items()))
            if cur != "币种缺失":
                metrics.append(metric("成功金额", result_cells(s)[-1], cur))
    rankings: Counter[tuple[str, str]] = Counter()
    names: dict[tuple[str, str], str] = {}
    for row in rows:
        if row.kind in PAY_TYPES and row.merchant_id:
            merchant = row.currency, row.merchant_id
            rankings[merchant] += row.n
            names[merchant] = max(names.get(merchant, ""), row.merchant_name or "商户名称缺失")
    tables = [
        table("按币种汇总", ["币种", *SUMMARY_COLUMNS],
              [[cur, *result_cells(s)] for cur, s in sorted(totals.items())]),
        table("每日交易", ["日期", "币种／覆盖", *SUMMARY_COLUMNS], daily_rows),
    ]
    if rankings:
        tables.append(table("商户消费 Top 5", ["币种", "商户名称", "消费笔数"], [
            [cur, names[(cur, merchant)], f"{count:,}"]
            for cur in sorted(totals)
            for (coin, merchant), count in [entry for entry in rankings.most_common()
                                            if entry[0][0] == cur][:5]
        ]))
    outcome = chapter(id_, label, inputs.status(key),
                      f"{coverage}。成功率按所有已验证消费笔数计算，金额按币种。", metrics=metrics, tables=tables)
    if inputs.fallback_days[key]:
        outcome['description'] += ' 部分日期仅由订单2终态数据补充，缺少初始状态，不能认定为完整交易尝试范围。'
    if comparison is not None:
        previous = summarize_payments(comparison.payments[key])
        previous_range = f"{comparison.start} 至 {comparison.end}"
        previous_coverage = len(comparison.known[key])
        if comparison.fallback_days[key]:
            outcome['description'] += ' 基期含仅由订单2终态补充的日期，全状态日均环比待补流水来源。'
        if inputs.status(key) == "available" and comparison.status(key) == "available":
            changes = []
            for cur, current in sorted(totals.items()):
                base = previous.get(cur)
                if base is None or base.rate is None or current.rate is None:
                    continue
                delta = current.rate - base.rate
                volume = daily_change(current.total, len(inputs.days), base.total, len(comparison.days), True)
                changes.append([cur, f"{base.total:,}", "—" if volume is None else f"{volume:+.2f}%", f"{delta:+.2f} 个百分点"])
            if changes:
                tables.append(table(f"环比基期 · {previous_range}（日均口径）",
                                    ["币种", "基期消费", "日均消费变化", "成功率变化"], changes))
        elif previous_coverage != len(comparison.days):
            outcome["description"] += (
                f" 对比期 {previous_range} 覆盖 {previous_coverage}/{len(comparison.days)} 天，"
                "等待完整覆盖后计算变化。"
            )
    if chart_values:
        outcome["chart"] = dict(title="每日消费成功率（%）",
                                labels=[day.isoformat()[5:] for day in inputs.days],
                                series=[dict(name=k, values=v) for k, v in sorted(chart_values.items())])
    return outcome


def _response_label(value: str | None) -> str:
    if not value:
        return "空值"
    return value if re.fullmatch(r"[A-Za-z0-9_.,;:/+\- ]{1,64}", value) else "其他原始响应"


def quality(inputs: Inputs, key: str, id_: str, label: str) -> dict[str, Any]:
    if key not in inputs.payments:
        return chapter(id_, label, "unavailable", "当前报表筛选未包含此通道。")
    failures: dict[str, Counter[str]] = defaultdict(Counter)
    for row in inputs.payments[key]:
        if row.kind in PAY_TYPES and row.status in FAILURE:
            failures[row.currency][_response_label(row.response)] += row.n
    tables = [table("原始失败响应 Top 5", ["币种", "原始响应码", "失败笔数"],
                    [[cur, code, f"{n:,}"] for cur, counter in sorted(failures.items())
                     for code, n in counter.most_common(5)])]
    label_groups: dict[str, list[PaymentGroup]] = defaultdict(list)
    verified_days = set()
    for row in inputs.order2[key]:
        if row.kind in PAY_TYPES and row.three_ds:
            label_groups[row.three_ds].append(row)
            verified_days.add(row.day)
    if label_groups:
        tables.append(table(f"订单2 3DS 标签（{len(verified_days)} 天）",
                            ["标签", "币种", "消费", "成功", "成功率"],
                            [[name, cur, f"{s.total:,}", f"{s.success:,}", percentage(s.rate)]
                             for name, rows in sorted(label_groups.items())
                             for cur, s in sorted(summarize_payments(rows).items())]))
    desc = "原始响应按源值统计。3DS 独立认证子类和原因分类待核。"
    return chapter(id_, label, "partial" if failures or label_groups else "unavailable", desc, tables=tables)


def event_chapter(inputs: Inputs) -> dict[str, Any]:
    if inputs.channel:
        return chapter("events", "拒付与欺诈", "unavailable", "独立事件缺少可用于本通道筛选的支付通道 ID。")
    chargeback = inputs.events("chargeback_events")
    fraud = inputs.events("fraud_events")
    columns = ["事件日期", "币种", "源行数", "金额", "金额空值"]
    return chapter("events", "拒付与欺诈", "partial" if chargeback or fraud else "unavailable",
                   "各事件视图按已验收日期独立统计。拒付率、通道归属和原订单关联待核。",
                   tables=[table("拒付", columns, chargeback), table("欺诈", columns, fraud)])


def card_chapter(inputs: Inputs) -> dict[str, Any]:
    grouped: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    for channel, rows in inputs.order2.items():
        for row in rows:
            if row.kind in PAY_TYPES and row.bin6 and re.fullmatch(r"[0-9]{6}", row.bin6):
                grouped[channel, row.currency][row.bin6] += row.n
    return chapter("cards", "卡号数据分析 · BIN6", "partial" if grouped else "unavailable",
                   "BIN6 使用已验收订单2。稳定卡标识、发卡行和卡产品仍待确认。",
                   tables=[table("BIN6 消费 Top 5", ["通道", "币种", "BIN6", "消费"],
                                 [[ch, cur, bin6, f"{n:,}"] for (ch, cur), counts in sorted(grouped.items())
                                  for bin6,n in counts.most_common(5)])])


def build_chapters(inputs: Inputs, comparison: Inputs) -> list[dict[str, Any]]:
    mpgs = overview(inputs, "1388", "mpgs", "巴林 MPGS · 整体交易情况", comparison)
    wp = overview(inputs, "1261", "wp", "香港 WP · 整体交易情况", comparison)
    for key, summary in (("1388", mpgs), ("1261", wp)):
        wallet = inputs.wallet(key)
        if wallet:
            summary["tables"].append(table("钱包日结 · 已验收商户样本",
                                          ["支付通道", "币种", "钱包", "成功", "普通退款",
                                           "已有成功金额", "金额缺值", "净笔数", "净额"], wallet))
    trial = [overview(inputs, k, "trial-" + k, CHANNELS[k][0]) for k in ("1389", "1377")]
    trial = [item for item in trial if item["id"].split("-")[-1] in inputs.payments]
    trials = chapter("trial", "试运行卡通道 · Sipay 与 MTS 卡",
                     "available" if trial and all(t["state"] == "available" for t in trial)
                     else "partial" if any(t["state"] != "unavailable" for t in trial) else "unavailable",
                     "通道异步最终状态待确认。", tables=[
                         {**t, "title": f"{item['title']} · {t['title']}"}
                         for item in trial for t in item["tables"]])
    return [
        overview(inputs, "1371", "qr", "俄罗斯 QR（MTS SBP） · 交易情况"),
        mpgs, quality(inputs, "1388", "mpgs-quality", "巴林 MPGS · 交易质量分析"),
        event_chapter(inputs), wp,
        quality(inputs, "1261", "wp-quality", "香港 WP · 交易质量分析"),
        card_chapter(inputs), trials,
    ]


class ReportService:
    def __init__(self, engine: Engine, configuration: Path):
        self.engine = engine
        self.configuration = configuration

    def create(self, start: date, end: date, currency: str | None, channel: str | None, *,
               comparison_start_date: date | None = None, comparison_end_date: date | None = None,
               narrative_variables: dict[str, str] | None = None,
               narrative_overrides: dict[str, str] | None = None) -> dict[str, Any]:
        if end < start or (end - start).days >= 366:
            raise ValueError("Select an inclusive report range of 1 to 366 days")
        if start < date(2000, 1, 1):
            raise ValueError("Report dates must be in the year 2000 or later")
        if channel and channel not in CHANNELS:
            raise ValueError("Unknown card report channel")
        if (comparison_start_date is None) != (comparison_end_date is None):
            raise ValueError("Supply both comparison dates")
        comparison_start = comparison_start_date or start - timedelta(days=6)
        comparison_end = comparison_end_date or start
        if (comparison_start < date(2000, 1, 1) or comparison_end < comparison_start
                or (comparison_end - comparison_start).days >= 366):
            raise ValueError("Select an inclusive comparison range of 1 to 366 days")
        narrative = narrative_settings(end, narrative_variables or {}, narrative_overrides or {})
        definition, config_digest = load_configuration(self.configuration)
        created = now()
        report: dict[str, Any] = dict(id=uuid4().hex, created_at=created.isoformat() + "Z",
                                     start_date=str(start), end_date=str(end), currency=currency,
                                     payment_channel_id=channel, rule_version=RULES,
                                     configuration=config_digest, comparison_basis='daily_average',
                                     metric_definitions=metric_definitions(), narrative_configuration=narrative)
        with self.engine.begin() as con:
            inputs = Inputs(con, definition, start, end, currency, channel)
            comparison = Inputs(con, definition, comparison_start, comparison_end, currency, channel)
            report["chapters"] = LongReport(inputs, comparison, narrative).build(build_chapters(inputs, comparison))
            report["comparison_start_date"] = str(comparison.start)
            report["comparison_end_date"] = str(comparison.end)
            report['comparison_coverage'] = {
                key: dict(current_dates=[str(d) for d in sorted(inputs.known[key])],
                          comparison_dates=[str(d) for d in sorted(comparison.known[key])],
                          missing_current_dates=[str(d) for d in inputs.days if d not in inputs.known[key]],
                          missing_comparison_dates=[str(d) for d in comparison.days if d not in comparison.known[key]],
                          terminal_only_current_dates=[str(d) for d in sorted(inputs.fallback_days[key])],
                          terminal_only_comparison_dates=[str(d) for d in sorted(comparison.fallback_days[key])])
                for key in inputs.payments
            }
            for batch, version in comparison.manifest.items():
                inputs.manifest[batch] = max(version, inputs.manifest.get(batch, 0))
            report["input_batches"] = [dict(batch_id=batch, max_row_version=version)
                                       for batch, version in sorted(inputs.manifest.items())]
            con.execute(snapshots.insert().values(id=report["id"], created_at=created, payload=report))
            persisted = con.execute(sa.select(snapshots.c.payload).where(
                snapshots.c.id == report["id"]
            )).scalar_one()
            if not isinstance(persisted, dict):
                raise RuntimeError("Report snapshot could not be read back")
        return persisted

    def get(self, id_: str) -> dict[str, Any] | None:
        with self.engine.connect() as con:
            payload = con.execute(sa.select(snapshots.c.payload).where(snapshots.c.id == id_)).scalar_one_or_none()
        return payload if isinstance(payload, dict) else None
