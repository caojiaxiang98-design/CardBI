"""Reference report inventory, metric bindings, and reproducible analysis text."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
import re
from typing import TYPE_CHECKING, Any

from cardbi.collection.report_metrics import (
    FAILURE, PAY_TYPES, PaymentGroup, daily_change, money, percentage,
    percentage_points, ratio, result_cells, summarize_payments,
    summarize_merchant_events,
)

if TYPE_CHECKING:
    from cardbi.collection.report import Inputs


# Order, columns, and commentary regions follow the user-supplied eight-page reference.
LAYOUT = {
    'qr': [
        ('qr-daily', '重点商户每日交易明细', 'table', 'left', '日期|币种|总笔数|成功|失败|未支付|成功率|成功金额'),
        ('qr-volume', '交易量分析', 'note', 'left', ''),
        ('qr-success', '重点商户成功率说明', 'note', 'left', ''),
        ('qr-merchants', '商户分布', 'table', 'right', '商户|币种|笔数|占比|成功|成功率|成功金额'),
        ('qr-history', '重点商户历史对比', 'table', 'right', '区间|币种|总笔数|日均|成功|失败|未支付|成功率'),
        ('qr-status', '状态结构', 'bars', 'right', '状态|占比|笔数'),
        ('qr-unpaid', '未支付转化分析', 'note', 'right', ''),
    ],
    'mpgs': [
        ('mpgs-brands', '卡组细分（源卡组织）', 'table', 'left', '卡组|币种|笔数|成功|失败|成功率|环比（百分点）|成功金额|笔数占比'),
        ('mpgs-merchants', '商户维度环比（日均笔数）', 'table', 'left', '商户|币种|日均笔数|环比|成功率|成功率变化（百分点）'),
        ('mpgs-merchant-analysis', '商户结构变化说明', 'note', 'left', ''),
        ('mpgs-wallet', '手机钱包', 'table', 'right', '类型|币种|笔数|成功|成功率|环比|成功金额'),
        ('mpgs-wallet-card', '钱包 × 卡组交叉成功率', 'table', 'right', '钱包|MADA(Visa)|MADA(MC)|VISA|MC'),
        ('mpgs-wallet-analysis', '钱包环比说明', 'note', 'right', ''),
        ('mpgs-daily', '每日交易明细', 'table', 'right', '日期|币种|笔数|成功|成功率|成功金额'),
        ('mpgs-daily-analysis', '每日变化说明', 'note', 'right', ''),
    ],
    'mpgs-quality': [
        ('mpgs-failure-categories', '失败原因大类分布', 'bars', 'left', '类别|失败占比|失败笔数'),
        ('mpgs-three-ds', '3DS 认证流失子类细分', 'table', 'left', '3DS 子类|笔数|失败占比|上期占比'),
        ('mpgs-pending', 'PENDING 原因分析', 'note', 'left', ''),
        ('mpgs-amount-bands', '金额档失败率', 'table', 'left', '金额档（原币种）|币种|交易笔数|失败笔数|失败率|上期失败率'),
        ('mpgs-anomaly', '小时异常与商户事件分析', 'note', 'right', ''),
        ('mpgs-bin', '交易卡号（BIN6）分析', 'table', 'right', 'BIN6|币种|笔数|占比|唯一卡数|成功率|失败笔数|失败占比'),
        ('mpgs-recovery', '失败挽回空间与拦截建议', 'note', 'right', ''),
        ('mpgs-raw-responses', '原始失败响应', 'table', 'right', '币种|响应码|失败笔数|失败占比'),
    ],
    'events': [
        ('chargeback-details', '本期新增拒付商户明细', 'table', 'left', '拒付 RRN|原交易时间|BIN6|卡组|金额|商户|钱包'),
        ('chargeback-structure', '拒付结构', 'table', 'left', 'BIN6（卡组）|笔数|币种|金额|说明'),
        ('chargeback-card-analysis', '拒付卡分析与处理建议', 'note', 'right', ''),
        ('chargeback-bin-analysis', '新增 BIN6 观察', 'note', 'right', ''),
        ('chargeback-assessment', '拒付率判定', 'note', 'right', ''),
        ('chargeback-events', '独立拒付事件（已验收来源范围）', 'table', 'full', '事件日期|币种|源行数|金额|金额空值'),
        ('fraud-events', '独立欺诈事件（已验收来源范围）', 'table', 'full', '事件日期|币种|源行数|金额|金额空值'),
    ],
    'wp': [
        ('wp-merchants', '商户维度环比（日均笔数）', 'table', 'left', '商户|币种|日均笔数|环比|成功率|成功率变化（百分点）'),
        ('wp-merchant-analysis', '商户变化说明', 'note', 'left', ''),
        ('wp-average-amount', '笔均金额变化', 'note', 'left', ''),
        ('wp-daily', '每日交易明细', 'table', 'right', '日期|币种|笔数|成功|失败|成功率|成功金额'),
        ('wp-daily-analysis', '每日变化说明', 'note', 'right', ''),
        ('wp-three-ds', '3DS 维度', 'table', 'right', '类型|币种|笔数|成功|成功率|环比（百分点）'),
        ('wp-three-ds-analysis', '3DS 结构说明', 'note', 'right', ''),
    ],
    'wp-quality': [
        ('wp-summary-events', '商户汇总 · 拒付与欺诈（非逐笔关联）', 'table', 'full', '期间|币种|指标|已知笔数小计|已知金额小计|笔数字段空值行|金额字段空值行|笔数字段零值行|金额字段零值行|源汇总行数'),
        ('wp-summary-event-daily', '商户汇总 · 本期每日拒付与欺诈', 'table', 'full', '日期|币种|指标|已知笔数小计|已知金额小计|笔数字段空值行|金额字段空值行|笔数字段零值行|金额字段零值行|源汇总行数'),
        ('wp-summary-event-analysis', '商户汇总统计说明', 'note', 'full', ''),
        ('wp-merchant-risk', '重点商户成功率分析', 'note', 'left', ''),
        ('wp-bin', '交易卡号（BIN6）分析 · 按笔数 Top 5', 'table', 'left', 'BIN6|币种|笔数|占比|唯一卡数|成功率|失败笔数|失败占比'),
        ('wp-high-failure-bin', '失败率偏高 BIN6（样本≥100笔）', 'table', 'left', 'BIN6|币种|笔数|失败率|失败笔数'),
        ('wp-bin-advice', '处理建议', 'note', 'left', ''),
        ('wp-failures', '失败原因分布（原始响应）', 'table', 'right', '币种|响应码|失败笔数|失败占比'),
        ('wp-amount-bands', '金额档失败率', 'table', 'right', '金额档（原币种）|币种|交易笔数|失败笔数|失败率|上期失败率'),
        ('wp-rdr', 'RDR 退款（Visa 自动争议解决）', 'table', 'right', '指标|本期|上期|环比'),
        ('wp-rdr-analysis', 'RDR 变化说明', 'note', 'right', ''),
    ],
    'cards': [
        ('cards-mpgs-summary', 'MPGS（巴林）· 同卡跨商户', 'table', 'left', '卡类型|卡数|交易笔数|成功|失败|失败率'),
        ('cards-mpgs-distribution', '卡号关联商户数分布', 'table', 'left', '关联商户数|2家|3家|4家|5家|6家|7家|8家'),
        ('cards-mpgs-top', '典型卡在各商户的交易分布（Top 5）', 'table', 'left', '卡标识|总笔数|成功率|商户分布'),
        ('cards-mpgs-analysis', 'MPGS 跨商户说明', 'note', 'left', ''),
        ('cards-wp-summary', 'WP（香港）· 同卡跨商户', 'table', 'right', '卡类型|卡数|交易笔数|成功|失败|失败率|其中RDR'),
        ('cards-wp-top', '典型卡在各商户的交易分布（Top 5）', 'table', 'right', '卡标识|总笔数|成功|成功率|商户分布'),
        ('cards-wp-analysis', 'WP 跨商户说明', 'note', 'right', ''),
        ('cards-mpgs-share', 'MPGS 跨商户卡交易占比', 'bars', 'right', '期间|占比|交易笔数'),
        ('cards-share-analysis', '跨商户结构变化', 'note', 'right', ''),
    ],
    'trial': [
        ('trial-brands', 'Sipay 土耳其卡 · 卡组细分', 'table', 'left', '卡组|币种|笔数|成功|失败|成功率|环比（百分点）|成功金额|笔数占比'),
        ('trial-daily', '每日交易明细', 'table', 'left', '日期|币种|笔数|成功|成功率|成功金额'),
        ('trial-volume', '放量验证', 'note', 'left', ''),
        ('trial-mts', 'MTS 俄罗斯卡', 'note', 'left', ''),
        ('trial-merchants', '商户维度', 'table', 'right', '商户|币种|笔数|成功|成功率|成功金额'),
        ('trial-failures', '失败原因分布（原始响应）', 'table', 'right', '币种|响应码|失败笔数|失败占比'),
        ('trial-async', '异步状态不一致分析', 'note', 'right', ''),
        ('trial-merchant-analysis', '重点商户分析', 'note', 'right', ''),
    ],
}


def section_catalog() -> dict[str, list[dict[str, Any]]]:
    return {chapter: [dict(id=id_, title=title, kind=kind, column=column,
                          columns=columns.split('|') if columns else [], rows=[],
                          state='unavailable', description='待补齐对应字段或完整日期覆盖。',
                          text='', bindings=module_bindings(id_)) for id_, title, kind, column, columns in modules]
            for chapter, modules in LAYOUT.items()}


def module_bindings(id_: str) -> list[str]:
    if id_.startswith('wp-summary-event'):
        return ['merchant_summary_events']
    if id_ == 'mpgs-failure-categories':
        return ['failure_categories', 'failure_share']
    if id_ == 'mpgs-wallet-card':
        return ['wallet_card_rate']
    if id_ == 'qr-unpaid':
        return ['unpaid', 'unpaid_amount_share', 'unpaid_amount_bands']
    if id_.startswith('cards-'):
        return ['cross_merchant_cards', 'cross_merchant_share']
    if id_.startswith('chargeback-') or id_ == 'fraud-events':
        return ['chargeback_rate' if id_ == 'chargeback-assessment' else 'chargeback_structure']
    if 'rdr' in id_:
        return ['rdr']
    if 'unpaid' in id_ or id_ == 'qr-status':
        return ['unpaid']
    if 'three-ds' in id_ or 'pending' in id_:
        return ['pending_analysis' if id_.startswith('mpgs') else 'three_ds_tag']
    if 'wallet' in id_:
        return ['wallet_success', 'card_brand']
    if 'amount-band' in id_:
        return ['amount_band_failure']
    if 'bin' in id_:
        return ['bin_share']
    if 'async' in id_:
        return ['async_mismatch']
    if 'recover' in id_:
        return ['failure_recovery']
    if 'failure' in id_ or 'responses' in id_:
        return ['failure_share']
    if 'brand' in id_:
        return ['card_brand']
    if 'merchant' in id_:
        return ['merchant_comparison']
    return ['consumption_count', 'success_rate', 'volume_change']


def narrative_settings(end: date, variables: dict[str, str], overrides: dict[str, str]) -> dict[str, Any]:
    allowed = {'chargeback_month', 'chargeback_count', 'chargeback_success_count'}
    note_ids = {id_ for modules in LAYOUT.values() for id_, _, kind, _, _ in modules if kind == 'note'}
    if set(variables) - allowed or set(overrides) - (note_ids | {'chargeback_assessment'}):
        raise ValueError('Unknown analysis template or variable')
    values = {'chargeback_month': variables.get('chargeback_month', f'{end.month}月'),
              'chargeback_count': '—', 'chargeback_success_count': '—', 'chargeback_rate': '—'}
    for name in ('chargeback_count', 'chargeback_success_count'):
        value = variables.get(name, '')
        if value and not re.fullmatch(r'[0-9]{1,16}', value):
            raise ValueError('Analysis counts must be nonnegative integers of at most 16 digits')
        if value:
            values[name] = f'{int(value):,}'
    if len(values['chargeback_month']) > 32 or any(len(v) > 4000 for v in overrides.values()):
        raise ValueError('Analysis text exceeds the supported length')
    if variables.get('chargeback_count') and variables.get('chargeback_success_count'):
        rate = ratio(int(variables['chargeback_count']), int(variables['chargeback_success_count']))
        values['chargeback_rate'] = '—' if rate is None else f'{rate:.3f}%'
    return dict(variables=variables, overrides=overrides, values=values, origin='editorial')


def metric_definitions() -> dict[str, Any]:
    """The same identifiers bind calculations, module cells, and narrative placeholders."""
    definitions: dict[str, Any] = {
        'merchant_summary_events': dict(
            formula='SUM(non-null chargeback_count/amount or fraud_count/amount) over accepted source rows; null and zero rows counted separately',
            fields=['business_date', 'payment_channel_id', 'currency', 'in_period_flag',
                    'chargeback_count', 'chargeback_amount', 'fraud_count', 'fraud_amount'],
            requires='latest committed summary input per source day; preserve projection multiplicity; no order join or cohort rate',
            date_basis='source coalesce(trade_time, chargeback_time, fake_report_time); not a verified original-order cohort'),
        'consumption_count': dict(formula='COUNT(consumption rows)', fields=['trade_type', 'system_trace_no']),
        'daily_count': dict(formula='consumption_count / inclusive_calendar_days', fields=['business_date']),
        'volume_change': dict(formula='((current_count/current_days)/(base_count/base_days)-1)*100',
                              requires='complete current and comparison coverage, base_count>0'),
        'success_rate': dict(formula='successful_consumption_count / consumption_count * 100', fields=['trade_status']),
        'success_rate_change': dict(formula='current_success_rate - base_success_rate', unit='percentage_points'),
        'success_amount': dict(formula='SUM(trade_amount WHERE successful consumption)',
                               fields=['trade_amount', 'currency'], requires='all successful amounts known; currency separated'),
        'daily_amount_change': dict(formula='((current_success_amount/current_days)/(base_success_amount/base_days)-1)*100'),
        'average_success_amount': dict(formula='success_amount / success_count', requires='success_count>0, all amounts known'),
        'merchant_comparison': dict(formula='group consumption by institution, channel, merchant_id, currency; compare daily_count and success_rate', fields=['merchant_id']),
        'card_brand': dict(formula='group by raw card_type, currency; count, success, failure, success_rate, success_amount', fields=['card_type']),
        'three_ds_tag': dict(formula='group verified order2 consumption by three_ds_tag_raw and currency; successful_consumption/order2_consumption*100', requires='complete order2 date/tag coverage for comparison; terminal-source population only, not primary full lifecycle or authentication outcomes'),
        'amount_band_failure': dict(formula='failed_count_in_band / consumption_count_in_band * 100',
                                    bands=['<10', '[10,25)', '[25,50)', '[50,100)', '>=100'], fields=['trade_amount', 'currency']),
        'failure_share': dict(formula='failures_for_raw_response / all_failures_same_currency * 100', fields=['payment_response_code']),
        'failure_categories': dict(formula='mapped_category_failures / all_failures_same_currency *100',
                                   fields=['institution_id','payment_channel_id','card_type','payment_response_code','reason_category'],
                                   requires='approved versioned response-code dictionary; keep unmapped category visible'),
        'bin_share': dict(formula='consumption_for_BIN6 / known_BIN6_consumption_same_currency * 100', requires='disclose order2 coverage and unknown BIN6'),
        'hourly_success': dict(formula='successful_consumption_in_hour / consumption_in_hour * 100', fields=['trade_hour']),
        'wallet_success': dict(formula='SUM(success_count), SUM(success_amount)', requires='wallet sample scope; never divide sample by whole-channel attempts'),
        'wallet_card_rate': dict(formula='successes_in_wallet_card_group / attempts_in_same_wallet_card_group *100',
                                 fields=['original_order_id','wallet_type','card_type','trade_status','currency'],
                                 requires='verified wallet and card type on the same complete transaction population'),
        'chargeback_rate': dict(formula='configured_chargeback_count / configured_success_count * 100', precision=3,
                                source='manual configuration until original-order/channel linkage verified'),
        'chargeback_structure': dict(formula='verified events by BIN6/card_type/currency', requires='original order id, event id, channel mapping'),
        'pending_analysis': dict(formula='PENDING_count / failed_consumption * 100', requires='verified authentication outcome and order key'),
        'failure_recovery': dict(formula='failed card groups with later success / failed card groups', requires='stable card token, chronological order and fixed observation cutoff'),
        'high_frequency_failure': dict(formula='failures from card tokens with >=10 same-day attempts / all_failures *100',
                                      fields=['stable_card_token','original_order_id','trade_time','trade_status','merchant_id'],
                                      requires='complete same-day card population and approved retry threshold'),
        'rdr': dict(formula='RDR_refunds / all_refunds * 100; compare counts and amounts', requires='explicit RDR identifier, refund coverage'),
        'cross_merchant_cards': dict(formula='COUNT(DISTINCT stable_card_token WHERE distinct merchant_id>=2)', requires='stable card token; no masked-PAN unique-card inference'),
        'cross_merchant_share': dict(formula='consumption of cross-merchant card tokens / all channel consumption *100'),
        'async_mismatch': dict(formula='COUNT(order_id WHERE local_final_status != mapped_upstream_final_status)', requires='same original order id and verified final-state map'),
        'unpaid': dict(formula='COUNT(consumption WHERE verified unpaid status)', requires='1371 source and verified unpaid-state mapping'),
        'unpaid_amount_share': dict(formula='SUM(unpaid_amount) / SUM(success_amount) *100',
                                    fields=['trade_status','trade_amount','currency'], requires='verified unpaid-state mapping and full currency scope'),
        'unpaid_amount_bands': dict(formula='SUM(unpaid_amount_in_band) / SUM(all_unpaid_amount) *100',
                                    fields=['trade_status','trade_amount','currency'], requires='same unpaid population and currency in each band'),
    }
    required_fields = {
        'daily_count': ['business_date', 'trade_type', 'system_trace_no'],
        'volume_change': ['business_date', 'trade_type', 'system_trace_no'],
        'success_rate_change': ['business_date', 'trade_type', 'trade_status'],
        'daily_amount_change': ['business_date', 'trade_type', 'trade_status', 'trade_amount', 'currency'],
        'average_success_amount': ['trade_type', 'trade_status', 'trade_amount', 'currency'],
        'chargeback_rate': ['configured_chargeback_count', 'configured_success_count', 'configured_month'],
        'chargeback_structure': ['original_order_id', 'chargeback_case_id', 'payment_channel_id', 'retrieval_reference_no',
                                 'original_trade_time', 'bin6', 'card_type', 'currency', 'amount', 'merchant_id', 'wallet_type'],
        'pending_analysis': ['authentication_result', 'original_order_id', 'trade_status'],
        'failure_recovery': ['stable_card_token', 'original_order_id', 'trade_time', 'trade_status'],
        'rdr': ['rdr_flag', 'refund_order_id', 'refund_amount', 'currency', 'business_date'],
        'cross_merchant_cards': ['stable_card_token', 'merchant_id', 'business_date'],
        'cross_merchant_share': ['stable_card_token', 'merchant_id', 'business_date', 'trade_type'],
        'async_mismatch': ['original_order_id', 'local_final_status', 'upstream_final_status'],
        'unpaid': ['source_status_code', 'trade_status', 'trade_amount', 'business_date'],
        'wallet_success': ['wallet_type', 'success_count', 'success_amount', 'currency', 'business_date'],
    }
    for key, fields in required_fields.items():
        definitions[key]['fields'] = fields
    definitions['hourly_success']['requires'] = 'date/hour cells with at least 100 consumption attempts; verified business timezone'
    return definitions


def group_payments(rows: list[PaymentGroup], attribute: str) -> dict[tuple[str, str], list[PaymentGroup]]:
    grouped: dict[tuple[str, str], list[PaymentGroup]] = defaultdict(list)
    for row in rows:
        if row.kind in PAY_TYPES:
            grouped[row.currency, str(getattr(row, attribute) or '字段空值')].append(row)
    return grouped


def signed(value: Decimal | None, unit: str = '%') -> str:
    return '—' if value is None else f'{value:+.2f}{unit}'


class LongReport:
    def __init__(self, inputs: 'Inputs', comparison: 'Inputs', narrative: dict[str, Any]):
        self.inputs = inputs
        self.comparison = comparison
        self.narrative = narrative
        self.catalog = section_catalog()
        self.modules = {m['id']: m for items in self.catalog.values() for m in items}
        self.context: dict[tuple[str, str], dict[str, str]] = {}

    def put(self, id_: str, rows: list[list[str]], state: str, bindings: list[str], description: str = '') -> None:
        self.modules[id_].update(rows=rows, state=state, bindings=bindings, description=description)

    def note(self, id_: str, template: str, values: dict[str, str], bindings: list[str], state: str,
             *, editorial: bool = False) -> None:
        override = self.narrative['overrides'].get(id_)
        text = override if override is not None else template
        used = re.findall(r'\{\{([a-zA-Z_][a-zA-Z_0-9]*)\}\}', text)
        if state == 'available' and any(values.get(k, '—') == '—' for k in used):
            state = 'partial'
        rendered = re.sub(r'\{\{([a-zA-Z_][a-zA-Z_0-9]*)\}\}',
                          lambda match: values.get(match[1], '—'), text)
        self.modules[id_].update(text=rendered, bindings=bindings, variables={k: values.get(k) for k in used},
                                 state=state, origin='editorial' if editorial or override is not None else 'computed',
                                 description='人工配置的说明文字。' if editorial or override is not None else '')

    def available_state(self, channel: str) -> str:
        return self.inputs.status(channel) if channel in self.inputs.payments else 'unavailable'

    def order2_coverage(self, channel: str) -> dict[str, Any]:
        """Keep accepted source dates separate from currency-filtered metric rows."""
        coverage = {}
        for key, inputs in (('current', self.inputs), ('comparison', self.comparison)):
            rows = inputs.order2.get(channel, [])
            dates = getattr(inputs, 'order2_known', {}).get(channel, {r.day for r in rows})
            consumption = [r for r in rows if r.kind in PAY_TYPES]
            coverage[key] = dict(covered_dates=[str(d) for d in sorted(dates)],
                missing_dates=[str(d) for d in inputs.days if d not in dates], requested_days=len(inputs.days),
                consumption_rows=sum(r.n for r in consumption),
                missing_bin_rows=sum(r.n for r in consumption if not re.fullmatch(r'[0-9]{6}', r.bin6 or '')),
                missing_tag_rows=sum(r.n for r in consumption if not (r.three_ds or '').strip()))
        return coverage

    def overview(self, channel: str, prefix: str, *, brands: bool = True) -> list[dict[str, str]]:
        if channel not in self.inputs.payments:
            return []
        rows = self.inputs.payments[channel]
        current = summarize_payments(rows)
        previous = summarize_payments(self.comparison.payments.get(channel, []))
        state = self.available_state(channel)
        complete = state == 'available' and self.comparison.status(channel) == 'available'
        current_days = len(self.inputs.days)
        base_days = len(self.comparison.days)
        summary = []
        primary_currency = self.inputs.currency or {'1388':'USD', '1261':'USD', '1389':'TRY', '1371':'RUB'}.get(channel)
        if primary_currency not in current:
            primary_currency = next(iter(current), None)
        for currency, total in sorted(current.items()):
            base = previous.get(currency)
            change = daily_change(total.total, current_days, base.total if base else 0, base_days, complete)
            rate_change = percentage_points(total.rate, base.rate) if complete and base else None
            amount_known = total.known_amounts == total.success
            amount_change = daily_change(total.amount, current_days, base.amount if base else 0,
                                         base_days, complete and amount_known and bool(base and base.known_amounts == base.success))
            values = dict(currency=currency, count=f'{total.total:,}', success=f'{total.success:,}',
                          daily=f'{Decimal(total.total)/current_days:,.2f}', volume_change=signed(change),
                          base_daily='—' if not base or not complete else f'{Decimal(base.total)/base_days:,.2f}',
                          success_rate=percentage(total.rate), success_rate_change=signed(rate_change, '个百分点'),
                          success_amount=money(total.amount) if amount_known else '—',
                          amount_change=signed(amount_change), coverage=f'{len(self.inputs.known[channel])}/{current_days}',
                          average_amount=money(total.amount/total.success) if amount_known and total.success else '—',
                          base_average_amount=money(base.amount/base.success) if complete and base and base.success and base.known_amounts == base.success else '—')
            self.context[channel, currency] = values
            currency_metrics = [
                dict(label=f'总交易笔数 · {currency}', value=values['count'], detail=f"日均 {values['daily']}，环比 {values['volume_change']}"),
                dict(label=f'成功金额 · {currency}', value=values['success_amount'], detail=f"日均金额环比 {values['amount_change']}"),
                dict(label=f'成功率 · {currency}', value=values['success_rate'], detail=f"环比 {values['success_rate_change']}"),
                dict(label=f'失败／其他状态 · {currency}', value=f'{total.failure:,} / {total.other:,}', detail='其他状态保留源值，未支付／处理中映射待核'),
            ]
            if currency == primary_currency:
                summary.extend(currency_metrics)
        if not summary:
            summary = [dict(label=label, value='—', detail='对应数据待补齐')
                       for label in ('总交易笔数', '成功金额', '成功率', '失败／其他状态')]
        if brands:
            brand_rows = []
            base_groups = group_payments(self.comparison.payments.get(channel, []), 'card_type')
            for (currency, brand), items in sorted(group_payments(rows, 'card_type').items()):
                total = summarize_payments(items)[currency]
                base = summarize_payments(base_groups.get((currency, brand), [])).get(currency)
                delta = percentage_points(total.rate, base.rate) if complete and base else None
                brand_rows.append([brand, currency, f'{total.total:,}', f'{total.success:,}', f'{total.failure:,}',
                                   percentage(total.rate), signed(delta, ''), result_cells(total)[-1],
                                   percentage(ratio(total.total, current[currency].total))])
            for currency, total in sorted(current.items()):
                base = previous.get(currency)
                delta = percentage_points(total.rate, base.rate) if complete and base else None
                brand_rows.append(['合计', currency, f'{total.total:,}', f'{total.success:,}', f'{total.failure:,}',
                                   percentage(total.rate), signed(delta, ''), result_cells(total)[-1],
                                   percentage(ratio(total.total, total.total))])
            if prefix+'-brands' in self.modules:
                self.put(prefix+'-brands', brand_rows, state, ['card_brand', 'success_rate_change'],
                         '源卡组织原值；MADA 和卡产品需字典。')
        merchants = group_payments(rows, 'merchant_id')
        base_merchants = group_payments(self.comparison.payments.get(channel, []), 'merchant_id')
        merchant_rows = []
        merchant_notes: list[str] = []
        for (currency, merchant), items in sorted(merchants.items(), key=lambda pair: -sum(r.n for r in pair[1])):
            total = summarize_payments(items)[currency]
            base = summarize_payments(base_merchants.get((currency, merchant), [])).get(currency)
            name = next((r.merchant_name for r in items if r.merchant_name), merchant)
            if currency == primary_currency and len(merchant_notes) < 3:
                merchant_change = daily_change(total.total, current_days, base.total if base else 0,
                                               base_days, complete)
                merchant_notes.append(f'{name} 日均 {Decimal(total.total)/current_days:,.2f} 笔，'
                                      f'日均环比 {signed(merchant_change)}，成功率 {percentage(total.rate)}')
            if prefix == 'trial':
                merchant_rows.append([name, currency, f'{total.total:,}', f'{total.success:,}',
                                      percentage(total.rate), result_cells(total)[-1]])
            elif prefix == 'qr':
                merchant_rows.append([name, currency, f'{total.total:,}', percentage(ratio(total.total, current[currency].total)),
                                      f'{total.success:,}', percentage(total.rate), result_cells(total)[-1]])
            else:
                volume = daily_change(total.total, current_days, base.total if base else 0, base_days, complete)
                delta = percentage_points(total.rate, base.rate) if complete and base else None
                merchant_rows.append([name, currency, f'{Decimal(total.total)/current_days:,.2f}', signed(volume),
                                      percentage(total.rate), signed(delta, '')])
                if complete and base is None:
                    merchant_rows[-1][3] = '新增（基期0）'
        for currency, total in sorted(current.items()):
            base = previous.get(currency)
            if prefix == 'trial':
                merchant_rows.append(['合计',currency,f'{total.total:,}',f'{total.success:,}',percentage(total.rate),result_cells(total)[-1]])
            elif prefix == 'qr':
                merchant_rows.append(['合计',currency,f'{total.total:,}',percentage(ratio(total.total,total.total)),f'{total.success:,}',percentage(total.rate),result_cells(total)[-1]])
            else:
                change = daily_change(total.total,current_days,base.total if base else 0,base_days,complete)
                delta = percentage_points(total.rate,base.rate) if complete and base else None
                merchant_rows.append(['合计',currency,f'{Decimal(total.total)/current_days:,.2f}',signed(change),percentage(total.rate),signed(delta,'')])
        if prefix+'-merchants' in self.modules:
            self.put(prefix+'-merchants', merchant_rows, state, ['merchant_comparison'])
        daily = []
        for day in self.inputs.days:
            daily_totals = summarize_payments([r for r in rows if r.day == day])
            if not daily_totals:
                known = day in self.inputs.known[channel]
                cells = [str(day), self.inputs.currency or '全部币种' if known else '待补',
                         '0' if known else '—', '0' if known else '—']
                if prefix == 'wp':
                    cells.append('0' if known else '—')
                cells.extend(['—', '0.00' if known else '—'])
                daily.append(cells)
            for currency, total in sorted(daily_totals.items()):
                cells = [str(day), currency, f'{total.total:,}', f'{total.success:,}']
                if prefix == 'wp':
                    cells.append(f'{total.failure:,}')
                cells.extend([percentage(total.rate), result_cells(total)[-1]])
                daily.append(cells)
        for currency, total in sorted(current.items()):
            cells = ['合计' if state == 'available' else '合计（已覆盖）',currency,f'{total.total:,}',f'{total.success:,}']
            if prefix == 'wp':
                cells.append(f'{total.failure:,}')
            cells.extend([percentage(total.rate),result_cells(total)[-1]])
            daily.append(cells)
        if prefix+'-daily' in self.modules and prefix != 'qr':
            self.put(prefix+'-daily', daily, state, ['consumption_count', 'success_rate', 'success_amount'])
        default_currency = self.inputs.currency or {'1388':'USD', '1261':'USD', '1389':'TRY', '1371':'RUB'}.get(channel, '—')
        context = self.context.get((channel, default_currency), dict(currency=default_currency or '—', count='—',
                                  daily='—', base_daily='—', volume_change='—', success_rate='—', success_rate_change='—'))
        context['merchant_breakdown'] = '；'.join(merchant_notes) or '商户明细待补。'
        for note_id in (prefix+'-merchant-analysis', prefix+'-volume'):
            if note_id in self.modules:
                self.note(note_id, '本期 {{count}} 笔（{{currency}}），日均 {{daily}} 笔；基期日均 {{base_daily}} 笔，日均笔数环比 {{volume_change}}。\n{{merchant_breakdown}}。',
                          context, ['consumption_count', 'daily_count', 'volume_change', 'merchant_comparison'], state)
        if prefix+'-daily-analysis' in self.modules:
            self.note(prefix+'-daily-analysis', '本期成功率 {{success_rate}}，较基期变化 {{success_rate_change}}。各日笔数与成功率见上表；缺失日期不计为零。',
                      context, ['success_rate', 'success_rate_change'], state)
        if prefix == 'wp':
            self.note('wp-average-amount', '成功交易笔均金额由 {{base_average_amount}} 变为 {{average_amount}}（{{currency}}）；成功金额日均环比 {{amount_change}}。',
                      context, ['average_success_amount', 'daily_amount_change'], state)
        return summary

    def quality(self, channel: str, prefix: str) -> None:
        if channel not in self.inputs.payments:
            return
        rows = self.inputs.payments[channel]
        state = self.available_state(channel)
        totals = summarize_payments(rows)
        response_counts: dict[tuple[str, str], int] = defaultdict(int)
        for row in rows:
            if row.kind in PAY_TYPES and row.status in FAILURE:
                code = row.response or '字段空值'
                if row.response and not re.fullmatch(r'[A-Za-z0-9_.,;:/+\- ]{1,64}', row.response):
                    code = '其他原始响应'
                response_counts[row.currency, code] += row.n
        response_rows = [[cur, code, f'{count:,}', percentage(ratio(count, totals[cur].failure))]
                         for (cur, code), count in sorted(response_counts.items(), key=lambda item: -item[1])]
        response_id = {'mpgs':'mpgs-raw-responses', 'wp':'wp-failures', 'trial':'trial-failures'}[prefix]
        self.put(response_id, response_rows[:20], state, ['failure_share'], '原始响应码，不推测失败原因类别。')
        if prefix == 'trial':
            return
        groups = group_payments(rows, 'amount_bucket')
        base_groups = group_payments(self.comparison.payments.get(channel, []), 'amount_bucket')
        complete = state == 'available' and self.comparison.status(channel) == 'available'
        band_rows = []
        for currency in sorted(totals):
            for band in ('<10', '10–25', '25–50', '50–100', '≥100', '字段空值'):
                items = groups.get((currency, band), [])
                base_items = base_groups.get((currency, band), [])
                if band == '字段空值' and not items:
                    continue
                total = summarize_payments(items).get(currency)
                base = summarize_payments(base_items).get(currency)
                n = total.total if total else 0
                failed = total.failure if total else 0
                base_rate = ratio(base.failure, base.total) if complete and base else None
                band_rows.append([band, currency, f'{n:,}', f'{failed:,}', percentage(ratio(failed, n)), percentage(base_rate)])
        self.put(prefix+'-amount-bands', band_rows, state, ['amount_band_failure'],
                 '各币种分别按源交易金额划档；失败率分母为该档消费笔数。')
        bin_groups = group_payments(self.inputs.order2[channel], 'bin6')
        bin_groups = {key: value for key, value in bin_groups.items() if re.fullmatch(r'[0-9]{6}', key[1])}
        bin_totals: dict[str, int] = defaultdict(int)
        bin_failures: dict[str, int] = defaultdict(int)
        for (currency, _), items in bin_groups.items():
            total = summarize_payments(items)[currency]
            bin_totals[currency] += total.total
            bin_failures[currency] += total.failure
        bin_rows = []
        high_failure_rows = []
        for (currency, bin6), items in sorted(bin_groups.items(), key=lambda pair: -sum(r.n for r in pair[1])):
            total = summarize_payments(items)[currency]
            bin_rows.append([bin6, currency, f'{total.total:,}', percentage(ratio(total.total, bin_totals[currency])),
                             '—', percentage(total.rate), f'{total.failure:,}', percentage(ratio(total.failure, bin_failures[currency]))])
            failure_rate = ratio(total.failure, total.total)
            if total.total >= 100 and failure_rate is not None and failure_rate >= 95:
                high_failure_rows.append([bin6, currency, f'{total.total:,}', percentage(failure_rate), f'{total.failure:,}'])
        coverage = self.order2_coverage(channel)
        current = coverage['current']
        baseline = coverage['comparison']
        self.put(prefix+'-bin', bin_rows[:5], 'partial' if bin_rows else 'unavailable', ['bin_share'],
                 f"订单2来源日期覆盖 {len(current['covered_dates'])}/{current['requested_days']} 天，"
                 f"基期 {len(baseline['covered_dates'])}/{baseline['requested_days']} 天；"
                 f"本期消费 {current['consumption_rows']:,} 笔，BIN6缺失或无效 {current['missing_bin_rows']:,} 笔。"
                 '份额分母为订单2同币种已知 BIN6 消费笔数；终态来源不能代表主流水全生命周期。唯一卡数待稳定标识。')
        self.modules[prefix+'-bin'].update(source_coverage=coverage, source_population='order2_consumption')
        if prefix == 'wp':
            self.put('wp-high-failure-bin', high_failure_rows, 'partial' if bin_rows else 'unavailable',
                     ['bin_share', 'amount_band_failure'], '筛选同币种样本≥100笔且失败率≥95%的 BIN6。')
            self.modules['wp-high-failure-bin'].update(source_coverage=coverage, source_population='order2_consumption')
            worst = sorted(group_payments(rows, 'merchant_id').values(),
                           key=lambda items: -sum(r.n for r in items if r.status in FAILURE))
            if worst:
                items = worst[0]
                total = next(iter(summarize_payments(items).values()))
                context = dict(merchant=items[0].merchant_name or items[0].merchant_id or '商户名缺失',
                               count=f'{total.total:,}', failure_count=f'{total.failure:,}', success_rate=percentage(total.rate))
                self.note('wp-merchant-risk', '{{merchant}} 本期 {{count}} 笔，失败 {{failure_count}} 笔，成功率 {{success_rate}}。具体原因需关联已确认的响应码分类。',
                          context, ['merchant_comparison', 'failure_share'], state)
            self.note('wp-bin-advice', '高失败 BIN6 按样本量和失败率筛选，结合商户和原始响应进一步复核。卡产品、发卡行及风险性质待字典和事件依据。',
                      {}, ['bin_share', 'failure_share'], 'partial' if bin_rows else 'unavailable')
        else:
            self.put('mpgs-failure-categories', [[label, '—', '—'] for label in ('3DS认证流失', '余额不足', '发卡行／风控拒绝', '卡过期')],
                     'unavailable', ['failure_categories', 'failure_share'], '待补机构、通道与版本对应的失败原因字典。原始响应另表显示。')
            self.put('mpgs-three-ds', [[label, '—', '—', '—'] for label in
                                      ('认证未完成 PENDING', '认证被拒 REJECTED', '认证失败 FAILED',
                                       '认证进行中 IN_PROGRESS', '服务不可用 UNAVAILABLE')],
                     'unavailable', ['pending_analysis'], 'on/non 3DS 标签不能替代认证结果。')
            self.note('mpgs-pending', '待关联认证结果与原订单后计算 PENDING 笔数、失败占比、金额档分布及同卡后续成功情况。',
                      {}, ['pending_analysis', 'amount_band_failure', 'failure_recovery'], 'unavailable')
            hourly: dict[tuple[date, str], list[PaymentGroup]] = defaultdict(list)
            currency = self.inputs.currency or 'USD'
            for row in rows:
                if row.kind in PAY_TYPES and row.currency == currency and row.trade_hour is not None:
                    hourly[row.day, row.trade_hour].append(row)
            observations = []
            for (day, hour), items in hourly.items():
                total = summarize_payments(items)[currency]
                if total.total >= 100 and total.rate is not None:
                    observations.append((total.rate, day, hour, total))
            if observations:
                low, day, hour, total = min(observations, key=lambda item: (item[0],item[1],item[2]))
                baseline = summarize_payments([r for r in self.comparison.payments.get(channel, [])
                                              if r.trade_hour == hour and r.currency == currency]).get(currency)
                delta = percentage_points(low, baseline.rate) if complete and baseline else None
                self.note('mpgs-anomaly', '在样本≥100笔的日期小时单元中，{{day}} {{hour}}时成功率最低，为 {{low}}（{{success}} / {{count}} 笔）；基期同小时成功率 {{base_rate}}，变化 {{delta}}。认证或商户原因待关联核验。',
                          dict(day=str(day), hour=hour, low=percentage(low), success=f'{total.success:,}',
                               count=f'{total.total:,}', base_rate=percentage(baseline.rate) if complete and baseline else '—',
                               delta=signed(delta, '个百分点')),
                          ['hourly_success'], state)
            self.note('mpgs-recovery', '待补稳定卡标识、原订单和完整时间序列，分别计算高频失败占比、失败后成功占比及认证流失可挽回部分。',
                      {}, ['failure_recovery', 'high_frequency_failure', 'pending_analysis'], 'unavailable')

    def three_ds(self) -> None:
        channel = '1261'
        if channel not in self.inputs.order2:
            return
        groups = group_payments(self.inputs.order2[channel], 'three_ds')
        base_groups = group_payments(self.comparison.order2.get(channel, []), 'three_ds')
        coverage = self.order2_coverage(channel)
        current, baseline = coverage['current'], coverage['comparison']
        missing_current, missing_baseline = current['missing_tag_rows'], baseline['missing_tag_rows']
        complete = (not current['missing_dates'] and not baseline['missing_dates']
                    and missing_current == 0 and missing_baseline == 0)
        rows = []
        for (currency, tag), items in sorted(groups.items()):
            if tag == '字段空值' or not tag.strip():
                continue
            total = summarize_payments(items)[currency]
            base = summarize_payments(base_groups.get((currency, tag), [])).get(currency)
            delta = percentage_points(total.rate, base.rate) if complete and base else None
            rows.append([tag, currency, f'{total.total:,}', f'{total.success:,}', percentage(total.rate), signed(delta, '')])
        state = ('available' if rows else 'no_records') if complete else 'partial' if rows else 'unavailable'
        self.put('wp-three-ds', rows, state, ['three_ds_tag'],
                 f"订单2来源日期覆盖 {len(current['covered_dates'])}/{current['requested_days']} 天，"
                 f"基期 {len(baseline['covered_dates'])}/{baseline['requested_days']} 天。"
                 f'标签空值本期 {missing_current:,} 笔、基期 {missing_baseline:,} 笔。'
                 '各组分母仅订单2终态消费，不代表主流水全生命周期；来源已覆盖但币种筛选无记录时不补零。')
        self.modules['wp-three-ds'].update(source_coverage=coverage, source_population='order2_consumption')
        self.note('wp-three-ds-analysis', '3DS 分组按订单2终态消费的原始标签计算，各组成功率以组内消费笔数为分母；不替换主流水状态，不代表认证结果或全生命周期成功率。环比仅在两期来源日期及标签完整时计算。',
                  {}, ['three_ds_tag', 'success_rate_change'], state)

    def wallets(self) -> None:
        for channel, prefix in (('1388', 'mpgs'),):
            source = self.inputs.wallet(channel)
            rows = [[r[2], r[1], '—', r[3], '—', '—', r[5] if r[6] == '0' else '—'] for r in source]
            state = 'partial' if rows else 'unavailable'
            self.put(prefix+'-wallet', rows, state, ['wallet_success'],
                     '仅配置商户日结样本，缺少钱包尝试总数，不能推出全通道钱包占比和成功率。')
            self.put(prefix+'-wallet-card', [['Apple Pay', '—', '—', '—', '—'], ['Google Pay', '—', '—', '—', '—']],
                     'unavailable', ['wallet_card_rate'], '需同一交易同时具有钱包标识、卡组和最终状态。')
            self.note(prefix+'-wallet-analysis', '待补齐钱包逐笔标识及全通道覆盖后计算 Apple Pay、Google Pay 的占比、成功率、日均环比和卡组交叉成功率。现有日结样本单独展示。',
                      {}, ['wallet_success', 'card_brand', 'success_rate_change'], state)

    def summary_events(self) -> None:
        """Expose supported WP measures without changing event or RDR semantics."""
        coverage = {}
        all_rows: list[list[str]] = []
        current_rows: list[dict[str, Any]] = []
        complete = True
        source_id = None
        for label, key, inputs in (('本期', 'current', self.inputs), ('基期', 'comparison', self.comparison)):
            data = inputs.merchant_summary('1261')
            source_id = data['source_id'] or source_id
            covered = set(data['covered_dates'])
            missing = [str(day) for day in inputs.days if day not in covered]
            coverage[key] = dict(covered_dates=[str(day) for day in sorted(covered)], missing_dates=missing,
                                 requested_days=len(inputs.days), source_rows=len(data['rows']),
                                 zero_record_units=data.get('zero_record_units', {}),
                                 scope_state='partial' if missing and covered else 'unavailable' if missing
                                             else 'available' if data['rows'] else 'no_records')
            complete = complete and not missing
            totals = summarize_merchant_events(data['rows'])
            complete = complete and all(item.complete for item in totals)
            all_rows.extend(self._summary_event_cells(label, item) for item in totals)
            if key == 'current':
                current_rows = data['rows']
        state = ('available' if all_rows else 'no_records') if complete else 'partial' if all_rows else 'unavailable'
        description = ('按商户汇总视图的日期、通道1261及原币种统计，保留全部已验收行贡献；'
                       '日期是交易/拒付/欺诈侧日期的来源合并字段，不代表已关联原交易队列。'
                       '不与独立事件相加，不计算拒付率，也不推断RDR或机构归属。'
                       '已知小计仅累加非空字段；字段空值不作零，无记录不作数值零。'
                       '覆盖按整个来源日批次，筛选后无记录仍与未采集分开。')
        self.put('wp-summary-events', all_rows, state, ['merchant_summary_events'], description)
        self.modules['wp-summary-events'].update(source_coverage=coverage, source_id=source_id,
            source_table='ods_card_merchant_summary_version', payment_channel_id='1261',
            date_basis='coalesce(trade_time,chargeback_time,fake_report_time)')
        daily: dict[date, list[dict[str, Any]]] = defaultdict(list)
        for row in current_rows:
            daily[row['business_date']].append(row)
        rows = [self._summary_event_cells(str(day), item) for day, items in sorted(daily.items())
                for item in summarize_merchant_events(items)]
        current_complete = not coverage['current']['missing_dates'] and all(
            item.complete for item in summarize_merchant_events(current_rows))
        daily_state = ('available' if rows else 'no_records') if current_complete else 'partial' if rows else 'unavailable'
        self.put('wp-summary-event-daily', rows, daily_state, ['merchant_summary_events'], description)
        self.modules['wp-summary-event-daily']['source_coverage'] = coverage['current']
        detail = ('；'.join(f"{label}来源日覆盖 {len(coverage[key]['covered_dates'])}/{coverage[key]['requested_days']} 天"
                           for label, key in (('本期','current'), ('基期','comparison')))
                  + '。表内笔数和金额为已知字段小计；空值、零值按源汇总行分别计数，非事件笔数。'
                    '来源商户/通道分组可直接展示，不与缺少订单键的独立事件强行关联。')
        self.note('wp-summary-event-analysis', '{{summary}}', dict(summary=detail),
                  ['merchant_summary_events'], state)

    @staticmethod
    def _summary_event_cells(label: str, item: Any) -> list[str]:
        return [label, item.currency, '拒付' if item.kind == 'chargeback' else '欺诈',
                '—' if item.known_count is None else f'{item.known_count:,}', money(item.known_amount),
                str(item.count_null_rows), str(item.amount_null_rows),
                str(item.count_zero_rows), str(item.amount_zero_rows), str(item.source_rows)]

    def events(self) -> list[dict[str, str]]:
        values = self.narrative['values']
        assessment = self.narrative['overrides'].get('chargeback_assessment',
                      '低于行业标准值；拒付均为单卡多笔欺诈形态，未出现批量拒付')
        settings = {**values, 'assessment':assessment}
        valid = values['chargeback_rate'] != '—'
        self.note('chargeback-assessment', '{{chargeback_month}}累计 {{chargeback_count}} 笔 / {{chargeback_success_count}} 笔成功 = {{chargeback_rate}}。{{assessment}}',
                  settings, ['chargeback_rate'], 'partial' if valid else 'unavailable', editorial=True)
        self.modules['chargeback-assessment']['description'] = '统计数字来自本次人工配置，固定判定文案由用户维护。'
        for profile, id_ in (('chargeback_events', 'chargeback-events'), ('fraud_events', 'fraud-events')):
            rows = self.inputs.events(profile) if not self.inputs.channel else []
            self.put(id_, rows, 'partial' if rows else 'unavailable', ['chargeback_structure'],
                     '独立事件源范围，未确认支付通道及原订单关联。')
        for id_, definition in (
            ('chargeback-details', '原订单号、RRN、支付通道ID和钱包关联'),
            ('chargeback-structure', '已确认的通道事件集合与稳定事件键'),
        ):
            self.modules[id_].update(description='待补'+definition+'。', bindings=['chargeback_structure'])
        self.note('chargeback-card-analysis', '待逐笔关联原订单与稳定卡标识后，计算每卡拒付次数、涉及商户数、原交易日期和退款后续。',
                  {}, ['chargeback_structure', 'cross_merchant_cards'], 'unavailable')
        self.note('chargeback-bin-analysis', '新增 BIN6 需比较本期与历史已覆盖范围，并关联对应拒付事件；当前通道事件归属待核。',
                  {}, ['bin_share', 'chargeback_structure'], 'unavailable')
        self.put('wp-rdr', [[name, '—', '—', '—'] for name in ('RDR退款笔数', 'RDR金额', '占全部退款笔数')],
                 'unavailable', ['rdr'], '普通退款与 RDR 分别统计，需明确的 RDR 标识。')
        self.note('wp-rdr-analysis', '待补 RDR 标识及完整退款来源，分别比较笔数、金额、占全部退款的比例和笔均金额。',
                  {}, ['rdr', 'daily_amount_change'], 'unavailable')
        return [dict(label=f"{values['chargeback_month']}拒付笔数", value=values['chargeback_count'], detail='人工配置'),
                dict(label='拒付金额', value='—', detail='通道事件归属待核'),
                dict(label='拒付率', value=values['chargeback_rate'], detail=f"成功分母 {values['chargeback_success_count']}"),
                dict(label='本期新增 BIN6', value='—', detail='拒付逐笔关联待核')]

    def cards(self) -> None:
        for id_ in ('cards-mpgs-summary', 'cards-mpgs-distribution', 'cards-mpgs-top',
                    'cards-wp-summary', 'cards-wp-top', 'cards-mpgs-share'):
            self.modules[id_].update(bindings=['cross_merchant_cards', 'cross_merchant_share'],
                                     description='待补稳定卡标识。脱敏卡号组不能认定为真实唯一卡。')
        for id_ in ('cards-mpgs-analysis', 'cards-wp-analysis', 'cards-share-analysis'):
            self.note(id_, '同卡跨商户定义为同一稳定卡标识在本期关联至少2个商户号。卡数、商户数分布、交易占比与上期比较由同一固定数据范围计算，当前稳定标识待补。',
                      {}, ['cross_merchant_cards', 'cross_merchant_share'], 'unavailable')

    def build(self, chapters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_id = {item['id']:item for item in chapters}
        for channel, prefix in (('1371','qr'), ('1388','mpgs'), ('1261','wp'), ('1389','trial')):
            by_id[prefix]['metrics'] = self.overview(channel, prefix)
        by_id['mpgs']['metrics'].append(dict(label=f"{self.narrative['values']['chargeback_month']}拒付",
                                            value=self.narrative['values']['chargeback_count'], detail='人工配置统计范围'))
        by_id['wp']['metrics'].append(dict(label='唯一交易卡', value='—', detail='稳定卡标识待补'))
        # The trial's fourth card is the independent status-mismatch measure.
        by_id['trial']['metrics'] = by_id['trial']['metrics'][:3] + [
            dict(label='状态不一致订单', value='—', detail='本地／上游终态关联待核')]
        self.quality('1388', 'mpgs')
        self.quality('1261', 'wp')
        self.quality('1389', 'trial')
        self.wallets()
        self.three_ds()
        self.summary_events()
        by_id['events']['metrics'] = self.events()
        by_id['events']['title'] = '巴林 MPGS · 拒付情况'
        by_id['events']['description'] = '拒付统计范围与成功分母可配置，独立事件源暂未确认通道归属。'
        by_id['cards']['title'] = '卡号数据分析 · 同卡跨商户交易'
        by_id['cards']['state'] = 'unavailable'
        by_id['cards']['metrics'] = [dict(label=label, value='—', detail='稳定卡标识待补')
                                   for label in ('MPGS同卡跨商户卡数', 'WP同卡跨商户卡数')]
        self.cards()
        self.note('qr-unpaid', '待确认1371可取数来源、未支付状态和未支付金额，分别计算未支付率、金额档占比及后续转化。',
                  {}, ['unpaid', 'unpaid_amount_share', 'unpaid_amount_bands'], 'unavailable')
        self.note('qr-success', '整体及重点商户成功率以组内消费笔数为分母，成功率环比为百分点变化，小时范围按小时内笔数加权。',
                  {}, ['success_rate', 'success_rate_change', 'hourly_success'], self.available_state('1371'))
        if '1371' in self.inputs.payments:
            self.put('qr-status', [[label, '—', '—'] for label in ('成功','未支付','失败')], 'unavailable', ['unpaid'])
        self.note('trial-async', '待补可关联的原订单号、通道最终状态及本地最终状态。状态不一致笔数按同一订单的已确认终态比较，不将处理中直接认定为失败。',
                  {}, ['async_mismatch'], 'unavailable')
        mts = summarize_payments(self.inputs.payments.get('1377', []))
        text = '；'.join(f'{cur} 消费 {total.total:,} 笔，成功率 {percentage(total.rate)}' for cur,total in sorted(mts.items()))
        self.note('trial-mts', '{{mts}}', dict(mts=text or '待补完整期间数据。'), ['consumption_count','success_rate'], self.available_state('1377'))
        self.note('trial-merchant-analysis', '商户笔数、成功率与成功金额按同一机构、通道、币种及商户号聚合。具体原因由已验证的原始响应与商户事件说明补充。',
                  {}, ['merchant_comparison', 'failure_share'], self.available_state('1389'))
        for id_, modules in self.catalog.items():
            by_id[id_]['modules'] = modules
        return chapters
