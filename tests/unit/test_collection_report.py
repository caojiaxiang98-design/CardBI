"""Coverage and source precedence must not inflate CardBI report totals."""
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock

import sqlalchemy as sa

from cardbi.collection.report import PaymentGroup, summarize_payments


def test_summary_events_preserve_multiplicity_currency_zero_and_null():
    from cardbi.collection.report_metrics import summarize_merchant_events

    rows = [dict(currency='USD', chargeback_count=1, chargeback_amount=Decimal('250'),
                 fraud_count=0, fraud_amount=Decimal('0'))] * 2
    rows += [dict(currency='USD', chargeback_count=None, chargeback_amount=None,
                  fraud_count=None, fraud_amount=None),
             dict(currency='HKD', chargeback_count=0, chargeback_amount=Decimal('0'),
                  fraud_count=0, fraud_amount=Decimal('0'))]
    result = {(r.currency, r.kind): r for r in summarize_merchant_events(rows)}
    usd = result['USD', 'chargeback']
    assert (usd.known_count, usd.known_amount, usd.source_rows) == (2, Decimal('500'), 3)
    assert (usd.count_null_rows, usd.amount_null_rows, usd.count_zero_rows) == (1, 1, 0)
    assert not usd.complete
    assert result['HKD', 'chargeback'].known_count == 0
    assert result['HKD', 'chargeback'].complete
    assert result['USD', 'fraud'].count_zero_rows == 2
    missing = summarize_merchant_events([dict(currency=None, chargeback_count=None,
        chargeback_amount=None, fraud_count=None, fraud_amount=None)])[0]
    assert missing.known_count is None and missing.known_amount is None
    assert not missing.complete
    assert summarize_merchant_events([]) == []


def test_summary_inputs_bind_source_day_latest_batch_and_channel(monkeypatch):
    from cardbi.collection.report import Inputs

    monkeypatch.setattr(Inputs, '_summary_zero_records', lambda self: {})

    engine = sa.create_engine('sqlite://')
    with engine.begin() as c:
        c.exec_driver_sql('CREATE TABLE ingestion_batch (batch_id INTEGER, business_date DATE, '
                         'source_resource_id TEXT, institution_id TEXT, status TEXT)')
        c.exec_driver_sql('CREATE TABLE ods_card_merchant_summary_version '
            '(row_version_id INTEGER, batch_id INTEGER, business_date DATE, payment_channel_id TEXT, '
            'currency TEXT, in_period_flag INTEGER, chargeback_count INTEGER, chargeback_amount NUMERIC, '
            'fraud_count INTEGER, fraud_amount NUMERIC)')
        c.exec_driver_sql("INSERT INTO ingestion_batch VALUES "
            "(1,'2026-10-18','summary','@source-date','committed'),"
            "(2,'2026-10-18','summary','@source-date','committed'),"
            "(3,'2026-10-19','wrong','@source-date','committed'),"
            "(4,'2026-10-19','summary','@source-date','failed'),"
            "(5,'2026-10-19','summary','wrong','committed')")
        c.exec_driver_sql("INSERT INTO ods_card_merchant_summary_version VALUES "
            "(1,1,'2026-10-18','1261','USD',1,100,100,0,0),"
            "(2,2,'2026-10-18','1261','USD',1,1,250,0,0),"
            "(3,2,'2026-10-18','1261','USD',1,1,250,0,0),"
            "(4,2,'2026-10-18','1388','USD',1,100,100,0,0),"
            "(5,2,'2026-10-17','1261','USD',0,100,100,0,0),"
            "(6,3,'2026-10-19','1261','USD',1,100,100,0,0),"
            "(7,4,'2026-10-19','1261','USD',1,100,100,0,0),"
            "(8,5,'2026-10-19','1261','USD',1,100,100,0,0)")
        inputs = Inputs.__new__(Inputs)
        inputs.connection, inputs.start, inputs.end = c, date(2026,10,18), date(2026,10,19)
        inputs.definition = dict(source_profiles={'merchant_summary':{'view_id':'summary'}}, validated_dimensions={})
        inputs.currency, inputs.channel, inputs.manifest = None, '1261', {}
        result = inputs.merchant_summary('1261')
        assert result['covered_dates'] == [date(2026,10,18)]
        assert len(result['rows']) == 2
        assert sum(r['chargeback_count'] for r in result['rows']) == 2
        assert inputs.manifest == {2: 5}
        inputs.currency = 'HKD'
        filtered = inputs.merchant_summary('1261')
        assert filtered['rows'] == [] and filtered['covered_dates'] == result['covered_dates']
        inputs.channel = '1388'
        assert inputs.merchant_summary('1261')['covered_dates'] == []
        inputs.channel, inputs.currency = '1261', None
        inputs.manifest = {}
        c.exec_driver_sql("INSERT INTO ingestion_batch VALUES "
                         "(6,'2026-10-18','summary','@source-date','committed')")
        latest_empty = inputs.merchant_summary('1261')
        assert latest_empty['rows'] == []
        assert latest_empty['covered_dates'] == []
        assert inputs.manifest == {6: 0}
    engine.dispose()


def test_summary_zero_requires_successful_unit_and_single_date_count_evidence():
    from cardbi.collection.report import Inputs

    first = date(2026,10,18)
    p = dict(profile='merchant_summary', scope={}, start_date=str(first), end_date=str(first))
    proof = dict(day=str(first), status='no_records', source_rows=0, evidence_ref='zero-evidence')
    inputs = Inputs.__new__(Inputs)
    inputs.start = inputs.end = first
    inputs.connection = MagicMock()
    inputs.connection.execute.return_value = [
        ('good',p,dict(days=[proof])),
        ('nested',p,dict(collected=[dict(day=str(first), result=proof)])),
        ('not-zero',p,dict(days=[dict(proof,source_rows=1)])),
        ('boolean-not-count',p,dict(days=[dict(proof,source_rows=False)])),
        ('no-evidence',p,dict(days=[dict(proof,evidence_ref=None)])),
        ('wrong-day',p,dict(days=[dict(proof,day='2026-10-19')])),
        ('channel-only',dict(p,scope={'payment_channel_id':'1388'}),dict(days=[proof])),
    ]
    assert inputs._summary_zero_records() == {first: ['good','nested']}
    statement = str(inputs.connection.execute.call_args.args[0].compile(compile_kwargs={'literal_binds':True}))
    assert 'merchant_summary' in statement and 'no_records' in statement and 'completed' in statement


def test_report_counts_only_consumption_and_keeps_currency_separate():
    day = date(2026, 10, 29)
    rows = [
        PaymentGroup(day, "1388", "USD", "PAY", "成功", 3, Decimal("12.15"), 3),
        PaymentGroup(day, "1388", "USD", "PAY", "初始", 1, Decimal("4.00"), 1),
        PaymentGroup(day, "1388", "USD", "REFUND", "成功", 5, Decimal("50.00"), 5),
        PaymentGroup(day, "1388", "BHD", "PAY", "成功", 2, Decimal("0.10"), 2),
    ]
    result = summarize_payments(rows)
    assert result["USD"].total == 4
    assert result["USD"].success == 3
    assert result["USD"].other == 1
    assert result["USD"].amount == Decimal("12.15")
    assert result["BHD"].total == 2
    assert result["BHD"].amount == Decimal("0.10")
