from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cardbi.collection.long_report import LongReport, metric_definitions, narrative_settings, section_catalog
from cardbi.collection.report_metrics import PaymentGroup, daily_change, percentage_points, ratio
from cardbi.collection.report import Inputs


def test_daily_comparison_normalizes_eight_days_against_seven_days():
    assert daily_change(800, 8, 700, 7, True) == 0
    assert daily_change(400, 8, 700, 7, True) == -50
    assert daily_change(0, 8, 700, 7, True) == -100
    assert daily_change(800, 8, 700, 7, False) is None
    assert daily_change(800, 8, 0, 7, True) is None


def test_chargeback_rate_is_percent_and_success_rate_delta_is_percentage_points():
    assert f"{ratio(22, 136030):.3f}%" == "0.016%"
    assert ratio(0, 136030) == 0
    assert ratio(22, 0) is None
    assert ratio(None, 136030) is None
    assert percentage_points(Decimal('72.07'), Decimal('74.69')) == Decimal('-2.62')


def test_manual_narrative_values_are_explicit_and_derived_rate_is_not_editable():
    settings = narrative_settings(date(2026, 10, 29), {
        'chargeback_month': '10月', 'chargeback_count': '22',
        'chargeback_success_count': '136030',
    }, {'chargeback_assessment': '固定说明'})
    assert settings['values']['chargeback_rate'] == '0.016%'
    assert settings['origin'] == 'editorial'
    assert settings['variables']['chargeback_count'] == '22'
    with pytest.raises(ValueError):
        narrative_settings(date(2026, 10, 29), {'chargeback_count': '-1'}, {})
    with pytest.raises(ValueError):
        narrative_settings(date(2026, 10, 29), {'chargeback_rate': '0.1'}, {})


def test_all_eight_reference_chapters_have_missing_source_components():
    catalog = section_catalog()
    assert list(catalog) == ['qr', 'mpgs', 'mpgs-quality', 'events', 'wp', 'wp-quality', 'cards', 'trial']
    ids = {item['id'] for items in catalog.values() for item in items}
    assert {'qr-unpaid', 'mpgs-wallet-card', 'mpgs-three-ds', 'chargeback-details',
            'chargeback-assessment', 'wp-rdr', 'cards-mpgs-distribution', 'trial-async'} <= ids
    assert all(item['state'] == 'unavailable' for items in catalog.values() for item in items)


def test_narrative_is_bound_to_normalized_metrics_and_all_modules_survive_missing_sources():
    def inputs(start, days, success, failure):
        rows = [PaymentGroup(start, '1388', 'USD', 'PAY', '成功', success, Decimal(success*10), success,
                             merchant_id='merchant-1', merchant_name='Synthetic merchant', card_type='Visa'),
                PaymentGroup(start, '1388', 'USD', 'PAY', '失败', failure, Decimal(failure*10), failure,
                             merchant_id='merchant-1', merchant_name='Synthetic merchant', card_type='Visa')]
        channels = ['1371', '1388', '1261', '1389', '1377']
        dates = [start + timedelta(days=i) for i in range(days)]
        return SimpleNamespace(
            start=start, end=dates[-1], days=dates, currency=None, channel=None,
            payments={k: rows if k == '1388' else [] for k in channels},
            order2={k: [] for k in channels}, known={k: set(dates) if k == '1388' else set() for k in channels},
            status=lambda k: 'available' if k == '1388' else 'unavailable',
            wallet=lambda k: [], events=lambda k: [],
            merchant_summary=lambda k: dict(rows=[], covered_dates=[], source_id='summary'),
        )
    current = inputs(date(2026, 10, 22), 8, 640, 160)
    base = inputs(date(2026, 10, 16), 7, 490, 210)
    chapters = [dict(id=k, title=k, state='unavailable', metrics=[]) for k in section_catalog()]
    report = LongReport(current, base, narrative_settings(date(2026, 10, 29), {}, {})).build(chapters)
    modules = {m['id']:m for c in report for m in c['modules']}
    assert '日均 100.00 笔' in modules['mpgs-merchant-analysis']['text']
    assert '+0.00%' in modules['mpgs-merchant-analysis']['text']
    assert '+10.00个百分点' in modules['mpgs-daily-analysis']['text']
    assert modules['mpgs-brands']['rows'][0][6] == '+10.00'
    assert modules['chargeback-assessment']['variables']['chargeback_rate'] == '—'
    assert modules['cards-mpgs-summary']['state'] == 'unavailable'
    definitions = metric_definitions()
    assert all(binding in definitions for m in modules.values() for binding in m['bindings'])


def test_mysql_integer_hour_is_normalized_before_binding_analysis_text(monkeypatch):
    monkeypatch.setattr(Inputs, '_read_zero_records', lambda self: None)
    connection = MagicMock()
    connection.execute.return_value.mappings.return_value.all.return_value = [{
        'business_date': date(2026,10,22), 'source_resource_id': 'trades', 'batch_id': 1,
        'currency': 'USD', 'trade_type': 'PAY', 'trade_status': '成功', 'n': 100,
        'amount': Decimal('100.00'), 'known_amounts': 100, 'merchant_id': 'merchant-1',
        'merchant_name': 'Synthetic merchant', 'payment_response_code': '0',
        'three_ds_tag_raw': None, 'bin6': None, 'card_type': 'Visa', 'trade_hour': 19,
        'amount_bucket': '<10', 'row_version': 1,
    }]
    definition = {'source_profiles': {
        'overseas_card_transactions': {'view_id':'trades'}, 'card_orders': {'view_id':'orders'},
    }, 'validated_dimensions': {}}
    result = Inputs(connection, definition, date(2026,10,22), date(2026,10,22), 'USD', '1388')
    assert result.payments['1388'][0].trade_hour == '19'


def test_three_ds_empty_tags_do_not_pass_date_only_coverage():
    day = date(2026,10,22)
    row = PaymentGroup(day,'1261','USD','PAY','成功',10,Decimal('10.00'),10)
    inputs = SimpleNamespace(order2={'1261':[row]},days=[day])
    report = LongReport(inputs,inputs,narrative_settings(day,{},{}))
    report.three_ds()
    assert report.modules['wp-three-ds']['state'] == 'unavailable'
    assert '10' in report.modules['wp-three-ds']['description']
    assert report.modules['wp-three-ds']['rows'] == []


def test_order2_terminal_only_fallback_cannot_claim_full_attempt_coverage(monkeypatch):
    monkeypatch.setattr(Inputs, '_read_zero_records', lambda self: None)
    connection = MagicMock()
    connection.execute.return_value.mappings.return_value.all.return_value = [{
        'business_date': date(2026,10,22), 'source_resource_id': 'orders', 'batch_id': 1,
        'currency': 'USD', 'trade_type': '消费', 'trade_status': '成功', 'n': 100,
        'amount': Decimal('100.00'), 'known_amounts': 100, 'merchant_id': 'merchant-1',
        'merchant_name': 'Synthetic merchant', 'payment_response_code': '0',
        'three_ds_tag_raw': 'on 3DS', 'bin6': '123456', 'card_type': 'Visa', 'trade_hour': 19,
        'amount_bucket': '<10', 'row_version': 1,
    }]
    definition = {'source_profiles': {
        'overseas_card_transactions': {'view_id':'trades'}, 'card_orders': {'view_id':'orders'},
    }, 'validated_dimensions': {}}
    result = Inputs(connection, definition, date(2026,10,22), date(2026,10,22), 'USD', '1388')
    assert result.status('1388') == 'partial'


def test_order2_full_dates_survive_currency_filter_without_replacing_primary(monkeypatch):
    monkeypatch.setattr(Inputs, '_read_zero_records', lambda self: None)
    day = date(2026,10,22)
    row = dict(business_date=day, source_resource_id='trades', batch_id=1,
        currency='USD', trade_type='PAY', trade_status='初始', n=2, amount=Decimal('2'),
        known_amounts=2, merchant_id='synthetic', merchant_name='Synthetic',
        payment_response_code=None, three_ds_tag_raw=None, bin6=None, card_type='Visa',
        trade_hour=19, amount_bucket='<10', row_version=1)
    connection = MagicMock()
    connection.execute.return_value.mappings.return_value.all.return_value = [row,
        dict(row,source_resource_id='orders',batch_id=2,trade_type='消费',trade_status='成功',n=1,
             amount=Decimal('1'),known_amounts=1,three_ds_tag_raw='on 3DS',bin6='123456')]
    definition = dict(source_profiles={'overseas_card_transactions':{'view_id':'trades'},
                                      'card_orders':{'view_id':'orders'}}, validated_dimensions={})
    result = Inputs(connection,definition,day,day,None,'1261')
    assert sum(r.n for r in result.payments['1261']) == 2
    assert result.payments['1261'][0].status == '初始'
    assert sum(r.n for r in result.order2['1261']) == 1
    result = Inputs(connection,definition,day,day,'HKD','1261')
    assert result.order2['1261'] == []
    assert result.order2_known['1261'] == {day}


def test_three_ds_complete_source_with_empty_currency_is_no_records_not_missing_dates():
    day = date(2026,10,22)
    inputs = SimpleNamespace(order2={'1261':[]}, order2_known={'1261':{day}}, days=[day])
    report = LongReport(inputs,inputs,narrative_settings(day,{},{}))
    report.three_ds()
    module = report.modules['wp-three-ds']
    assert module['state'] == 'no_records'
    assert module['source_coverage']['current']['covered_dates'] == [str(day)]
    assert module['source_coverage']['current']['missing_dates'] == []


def test_three_ds_complete_terminal_source_discloses_own_population():
    day = date(2026,10,22)
    row = PaymentGroup(day,'1261','USD','消费','成功',2,Decimal('10'),2,three_ds='on 3DS')
    inputs = SimpleNamespace(order2={'1261':[row]},order2_known={'1261':{day}},days=[day])
    report = LongReport(inputs,inputs,narrative_settings(day,{},{}))
    report.three_ds()
    module = report.modules['wp-three-ds']
    assert module['state'] == 'available'
    assert module['source_population'] == 'order2_consumption'
    assert '终态' in module['description'] and '全生命周期' in module['description']


def test_bin6_discloses_full_source_dates_and_unknown_bins_without_card_identity():
    day = date(2026,10,22)
    known = PaymentGroup(day,'1261','USD','消费','成功',2,Decimal('10'),2,bin6='123456')
    unknown = PaymentGroup(day,'1261','USD','消费','失败',1,Decimal('1'),1)
    inputs = SimpleNamespace(payments={'1261':[known,unknown]},order2={'1261':[known,unknown]},
        order2_known={'1261':{day}},days=[day],status=lambda k:'available')
    report = LongReport(inputs,inputs,narrative_settings(day,{},{}))
    report.quality('1261','wp')
    module = report.modules['wp-bin']
    assert module['state'] == 'partial'
    assert module['source_coverage']['current']['covered_dates'] == [str(day)]
    assert 'BIN6缺失或无效 1 笔' in module['description']
    assert module['rows'][0][3:5] == ['100.00%', '—']


def test_wp_summary_events_show_known_subtotals_without_event_link_or_rate():
    first = date(2026,10,22)
    def inputs(rows, covered):
        return SimpleNamespace(days=[first, first+timedelta(days=1)],
            merchant_summary=lambda channel: dict(rows=rows, covered_dates=covered, source_id='summary'))
    rows = [dict(business_date=first, currency='USD', chargeback_count=2,
                 chargeback_amount=Decimal('400.00'), fraud_count=0, fraud_amount=Decimal('0')),
            dict(business_date=first, currency='USD', chargeback_count=None,
                 chargeback_amount=None, fraud_count=None, fraud_amount=None),
            dict(business_date=first, currency='HKD', chargeback_count=0,
                 chargeback_amount=Decimal('0'), fraud_count=0, fraud_amount=Decimal('0'))]
    report = LongReport(inputs(rows, [first]), inputs([], []), narrative_settings(first, {}, {}))
    report.summary_events()
    module = report.modules['wp-summary-events']
    assert module['state'] == 'partial'
    assert module['source_coverage']['current']['missing_dates'] == ['2026-10-23']
    assert module['source_coverage']['comparison']['missing_dates'] == ['2026-10-22','2026-10-23']
    usd = next(r for r in module['rows'] if r[:3] == ['本期', 'USD', '拒付'])
    assert usd[3:9] == ['2', '400.00', '1', '1', '0', '0']
    hkd = next(r for r in module['rows'] if r[:3] == ['本期', 'HKD', '拒付'])
    assert hkd[3:5] == ['0', '0.00']
    assert report.modules['wp-summary-event-daily']['rows']
    assert '不与独立事件相加' in module['description']
    assert 'chargeback_rate' not in module['bindings']
    assert report.modules['wp-rdr']['state'] == 'unavailable'
    assert '已知' in report.modules['wp-summary-event-analysis']['text']


def test_wp_summary_no_rows_with_verified_coverage_is_not_numeric_zero():
    first = date(2026,10,22)
    source = SimpleNamespace(days=[first], merchant_summary=lambda channel:
        dict(rows=[], covered_dates=[first], source_id='summary'))
    report = LongReport(source, source, narrative_settings(first, {}, {}))
    report.summary_events()
    module = report.modules['wp-summary-events']
    assert module['state'] == 'no_records'
    assert module['rows'] == []
    assert module['source_coverage']['current']['covered_dates'] == [str(first)]
    assert '无记录' in module['description']


def test_summary_zero_is_available_only_when_fields_and_both_periods_are_complete():
    first = date(2026,10,22)
    rows = [dict(business_date=first, currency='HKD', chargeback_count=0,
                 chargeback_amount=Decimal('0.00'), fraud_count=0, fraud_amount=Decimal('0.00'))]
    source = SimpleNamespace(days=[first], merchant_summary=lambda channel:
        dict(rows=rows, covered_dates=[first], source_id='summary'))
    report = LongReport(source, source, narrative_settings(first, {}, {}))
    report.summary_events()
    assert report.modules['wp-summary-events']['state'] == 'available'
    assert report.modules['wp-summary-event-daily']['state'] == 'available'
    assert all(row[3:5] == ['0','0.00'] for row in report.modules['wp-summary-events']['rows'])
    rows[0]['currency'] = None
    report.summary_events()
    assert report.modules['wp-summary-events']['state'] == 'partial'
    assert report.modules['wp-summary-events']['rows'][0][1] == '币种缺失'
