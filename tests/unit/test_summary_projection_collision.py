"""Synthetic evidence for narrowly accepted summary projection collisions."""
import csv
from datetime import date
from decimal import Decimal
import importlib.util
import json
import sys

import pytest
import sqlalchemy as sa

DAY = date(2026, 10, 18)
MAIN = 'Iff80808101a17d377d371c6c01a1bf6c45e23c1e'
SUMMARY = 'Iff808081019fb209b209418501a083f2e6472e33'


def load(name):
    spec = importlib.util.spec_from_file_location(name, f'ops/local-validation/{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def summary_row():
    return dict(business_date=DAY, payment_channel_id='1261', channel_id='channel',
                merchant_id='merchant', currency='HKD', card_type='MasterCard',
                trade_status='成功', trade_type='消费', order_count=1,
                order_amount=Decimal('250.00'), row_hash=b'identical',
                merchant_type='普通卡交易', channel_name='channel name')


@pytest.fixture
def evidence(monkeypatch):
    monkeypatch.syspath_prepend('ops/local-validation')
    engine = sa.create_engine('sqlite://')
    metadata = sa.MetaData()
    batch = sa.Table('ingestion_batch', metadata,
                     sa.Column('batch_id', sa.Integer, primary_key=True),
                     sa.Column('source_resource_id', sa.String), sa.Column('institution_id', sa.String),
                     sa.Column('business_date', sa.Date), sa.Column('status', sa.String),
                     sa.Column('created_at_utc', sa.DateTime), sa.Column('updated_at_utc', sa.DateTime))
    scope_columns = ('institution_id', 'payment_channel_id', 'channel_id', 'merchant_id', 'currency',
                     'card_type', 'trade_status', 'trade_type', 'trade_type_raw', 'payment_type_id',
                     'system_trace_no', 'system_reference_no')
    trade = sa.Table('ods_card_transaction_version', metadata,
                     sa.Column('row_version_id', sa.Integer, primary_key=True),
                     sa.Column('batch_id', sa.Integer), sa.Column('business_date', sa.Date),
                     *(sa.Column(k, sa.String) for k in scope_columns),
                     sa.Column('trade_amount', sa.Numeric(24, 2)))
    sample = summary_row()
    fact = sa.Table('ods_card_merchant_summary_version', metadata,
                    sa.Column('row_version_id', sa.Integer, primary_key=True),
                    sa.Column('batch_id', sa.Integer), sa.Column('source_row_number', sa.Integer),
                    sa.Column('row_hash', sa.LargeBinary), sa.Column('business_date', sa.Date),
                    *(sa.Column(k, sa.String) for k in sample if k not in
                      ('row_hash', 'business_date', 'order_count', 'order_amount')),
                    sa.Column('in_period_flag', sa.Integer),
                    sa.Column('order_count', sa.Integer), sa.Column('order_amount', sa.Numeric(24, 2)))
    metadata.create_all(engine)
    definition = {'source_profiles': {
        'overseas_card_transactions': {'view_id': MAIN},
        'merchant_summary': {'view_id': SUMMARY,
                             'fields': {k: k for k in sample if k != 'row_hash'},
                             'period_flag_field': 'in_period_flag'}},
        'backend_collection': [{'profile': 'overseas_card_transactions',
                                'scope': {'institution_id': 'institution', 'payment_channel_id': '1261'}}]}
    with engine.begin() as con:
        con.execute(batch.insert(), dict(batch_id=91, source_resource_id=MAIN,
                                         institution_id='institution', business_date=DAY, status='committed'))
        for i in (1, 2):
            con.execute(trade.insert(), dict(batch_id=91, business_date=DAY,
                institution_id='institution', payment_channel_id='1261', channel_id='channel',
                merchant_id='merchant', currency='HKD', card_type='MasterCard', trade_status='成功',
                trade_type='PAY', trade_type_raw='PAY', payment_type_id=f'type{i}',
                system_trace_no=f'trace{i}', system_reference_no=f'order{i}', trade_amount=Decimal('250')))
    return engine, batch, trade, fact, definition


def verify(evidence):
    engine, batch, _, _, definition = evidence
    with engine.begin() as con:
        return load('summary_projection_collision').verify_projection_collisions(
            con, batch, [summary_row(), summary_row()], transaction_batch_id=91,
            business_date=DAY, definition=definition)


def test_two_payment_types_accept_without_deleting_occurrences(evidence):
    result = verify(evidence)
    assert result['projection_collision_rows'] == 1
    assert result['transaction_batch_id'] == 91
    assert result['verification_policy'] == 'summary-payment-type-multiset-v1'


@pytest.mark.parametrize(('column', 'value'), [
    ('system_reference_no', 'order1'), ('system_trace_no', 'trace1'),
    ('payment_type_id', 'type1'), ('trade_amount', Decimal('249.99')),
    ('trade_amount', None), ('system_reference_no', None),
    ('currency', 'USD'), ('merchant_id', 'other'), ('business_date', date(2026, 10, 19)),
    ('trade_type_raw', 'PREAUTH'), ('institution_id', 'other'),
])
def test_invalid_transaction_evidence_rejected(evidence, column, value):
    engine, _, trade, _, _ = evidence
    with engine.begin() as con:
        con.execute(trade.update().where(trade.c.row_version_id == 2).values({column: value}))
    with pytest.raises(ValueError):
        verify(evidence)


@pytest.mark.parametrize(('column', 'value'), [
    ('status', 'pending'), ('source_resource_id', SUMMARY),
    ('business_date', date(2026, 10, 19)), ('institution_id', 'other'),
])
def test_wrong_ledger_evidence_rejected(evidence, column, value):
    engine, batch, _, _, _ = evidence
    with engine.begin() as con:
        con.execute(batch.update().where(batch.c.batch_id == 91).values({column: value}))
    with pytest.raises(ValueError):
        verify(evidence)


def test_equal_overall_amount_is_not_per_projection_proof(evidence):
    engine, _, trade, _, _ = evidence
    with engine.begin() as con:
        con.execute(trade.update().where(trade.c.row_version_id == 1).values(trade_amount=200))
        con.execute(trade.update().where(trade.c.row_version_id == 2).values(trade_amount=300))
    with pytest.raises(ValueError):
        verify(evidence)


@pytest.mark.parametrize('amount', [None, 'NaN', 'Infinity', 'invalid', '250.001'])
def test_unknown_or_invalid_summary_amount_rejected(evidence, amount):
    engine, batch, _, _, definition = evidence
    rows = [summary_row(), summary_row()]
    for row in rows:
        row['order_amount'] = amount
    with engine.begin() as con, pytest.raises(ValueError):
        load('summary_projection_collision').verify_projection_collisions(
            con, batch, rows, transaction_batch_id=91, business_date=DAY, definition=definition)


def test_missing_supporting_batch_rejected(evidence):
    engine, batch, _, _, definition = evidence
    with engine.begin() as con, pytest.raises(ValueError):
        load('summary_projection_collision').verify_projection_collisions(
            con, batch, [summary_row(), summary_row()], transaction_batch_id=999,
            business_date=DAY, definition=definition)


def test_configured_source_cannot_redefine_approved_evidence(evidence):
    evidence[-1]['source_profiles']['overseas_card_transactions']['view_id'] = SUMMARY
    with pytest.raises(ValueError):
        verify(evidence)


def test_summary_date_must_match_supporting_batch(evidence):
    engine, batch, _, _, definition = evidence
    rows = [summary_row(), summary_row()]
    for row in rows:
        row['business_date'] = date(2026, 10, 19)
    with engine.begin() as con, pytest.raises(ValueError):
        load('summary_projection_collision').verify_projection_collisions(
            con, batch, rows, transaction_batch_id=91, business_date=DAY, definition=definition)


def test_importer_preserves_counter_and_reimport_is_idempotent(evidence, monkeypatch, tmp_path, capsys):
    engine, _, _, fact, definition = evidence
    importer = load('import-scoped-source-facts')
    row = {k: str(v) for k, v in summary_row().items() if k != 'row_hash'}
    row['in_period_flag'] = '1'
    path = tmp_path / 'summary.csv'
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(row))
        writer.writeheader()
        writer.writerows([row, row])
    monkeypatch.setattr(importer, 'collection_configuration', lambda: definition)
    monkeypatch.setattr(importer, 'create_engine', lambda *a, **kw: engine)
    monkeypatch.setattr(importer, 'scoped_database_url', lambda: 'sqlite://')
    arguments = ['importer', 'merchant_summary', str(path), str(DAY), '2']
    monkeypatch.setattr(sys, 'argv', arguments)
    with pytest.raises(ValueError, match='exact duplicate'):
        importer.main()
    with engine.connect() as con:
        assert con.execute(sa.select(sa.func.count()).select_from(fact)).scalar_one() == 0
    monkeypatch.setattr(sys, 'argv', [*arguments, '--summary-transaction-batch', '91'])
    for expected_inserted in (2, 0):
        importer.main()
        result = json.loads(capsys.readouterr().out)
        assert result['inserted_rows'] == expected_inserted
        assert result['database_rows'] == 2
        assert result['projection_collision_rows'] == 1
        assert result['transaction_batch_id'] == 91
    with engine.connect() as con:
        hashes = list(con.execute(sa.select(fact.c.row_hash)).scalars())
        assert len(hashes) == 2 and hashes[0] == hashes[1]


def test_option_restricted_to_merchant_summary(monkeypatch):
    monkeypatch.syspath_prepend('ops/local-validation')
    importer = load('import-scoped-source-facts')
    monkeypatch.setattr(sys, 'argv', ['importer', 'fraud_events', 'unused.csv', str(DAY), '2',
                                     '--summary-transaction-batch', '91'])
    with pytest.raises(SystemExit):
        importer.main()
