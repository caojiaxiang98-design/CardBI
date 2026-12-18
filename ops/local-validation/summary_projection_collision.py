"""Verify summary projection multiplicity against a fixed committed transaction input."""
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, DecimalException
from typing import Any

from sqlalchemy import MetaData, Table, select
from sqlalchemy.engine import Connection

TRANSACTION_SOURCE = 'Iff80808101a17d377d371c6c01a1bf6c45e23c1e'
SUMMARY_SOURCE = 'Iff808081019fb209b209418501a083f2e6472e33'
POLICY = 'summary-payment-type-multiset-v1'
SCOPE_FIELDS = ('payment_channel_id', 'channel_id', 'merchant_id', 'currency',
                'card_type', 'trade_status', 'trade_type')
METHODS = {'消费': ('PAY', '消费', '预授权完成'), '退货': ('REFUND', '退货')}


def contribution(count: Any, amount: Any) -> tuple[int, Decimal]:
    if type(count) is not int or count <= 0 or amount is None:
        raise ValueError('Projection evidence requires positive counts and known amounts')
    try:
        value = Decimal(str(amount))
        valid = value.is_finite() and value == value.quantize(Decimal('0.01'))
    except DecimalException:
        valid = False
    if not valid:
        raise ValueError('Projection evidence amount is invalid')
    return count, value


def verify_payment_groups(summaries: list[dict[str, Any]], transactions: Sequence[Any]) -> None:
    """Each visible summary contribution needs its own distinct payment-type group."""
    expected = Counter(contribution(r['order_count'], r['order_amount']) for r in summaries)
    traces: set[str] = set()
    references: set[str] = set()
    payments: dict[str, list[Any]] = defaultdict(list)
    for row in transactions:
        trace, reference, payment_type = (row[name] for name in
                                         ('system_trace_no', 'system_reference_no', 'payment_type_id'))
        if any(not isinstance(v, str) or not v.strip() for v in (trace, reference, payment_type)):
            raise ValueError('Projection evidence has missing transaction identities or payment types')
        if trace in traces or reference in references:
            raise ValueError('Projection evidence repeats a transaction identity')
        traces.add(trace)
        references.add(reference)
        payments[payment_type].append(row)
    if len(payments) < 2:
        raise ValueError('Projection evidence requires distinct payment-type groups')
    observed: Counter[tuple[int, Decimal]] = Counter()
    for rows in payments.values():
        amount = sum((contribution(1, row['trade_amount'])[1] for row in rows), Decimal('0'))
        observed[(len(rows), amount)] += 1
    if observed != expected:
        raise ValueError('Payment-type contributions differ from the summary multiset')


def verify_projection_collisions(connection: Connection, batch: Table,
                                records: list[dict[str, Any]], *, transaction_batch_id: int,
                                business_date: date, definition: dict[str, Any]) -> dict[str, Any]:
    if type(transaction_batch_id) is not int or transaction_batch_id <= 0:
        raise ValueError('Invalid supporting transaction batch')
    sources = definition['source_profiles']
    if (sources['overseas_card_transactions']['view_id'] != TRANSACTION_SOURCE
            or sources['merchant_summary']['view_id'] != SUMMARY_SOURCE):
        raise ValueError('Projection verification requires the approved source definitions')
    ledger = connection.execute(select(batch).where(
        batch.c.batch_id == transaction_batch_id
    )).mappings().one_or_none()
    if (ledger is None or ledger['source_resource_id'] != TRANSACTION_SOURCE
            or ledger['business_date'] != business_date or ledger['status'] != 'committed'):
        raise ValueError('Supporting batch must be the committed overseas source on the target date')
    identities = Counter(row['row_hash'] for row in records)
    colliding = {digest for digest, n in identities.items() if n > 1}
    projection_scopes = {
        tuple(row[name] for name in SCOPE_FIELDS)
        for row in records if row['row_hash'] in colliding
    }
    configured = {entry['scope']['payment_channel_id']: entry['scope']['institution_id']
                  for entry in definition.get('backend_collection', [])
                  if entry['profile'] == 'overseas_card_transactions'}
    if not ledger['institution_id'] or ledger['institution_id'] not in configured.values():
        raise ValueError('Supporting institution is outside configured transaction scopes')
    fact = None
    for scope in projection_scopes:
        if any(not isinstance(v, str) or not v.strip() for v in scope):
            raise ValueError('Projection collision has an unknown grouping dimension')
        values = dict(zip(SCOPE_FIELDS, scope, strict=True))
        if configured.get(values['payment_channel_id']) != ledger['institution_id']:
            raise ValueError('Supporting institution differs from the collision channel scope')
        methods = METHODS.get(values['trade_type'])
        if methods is None:
            raise ValueError('Projection collision has an unverified transaction method')
        summaries = [r for r in records if tuple(r[name] for name in SCOPE_FIELDS) == scope]
        if any(r['business_date'] != business_date for r in summaries):
            raise ValueError('Projection collision has a different business date')
        if fact is None:
            fact = Table('ods_card_transaction_version', MetaData(), autoload_with=connection)
        conditions = [fact.c.batch_id == transaction_batch_id, fact.c.business_date == business_date,
                      fact.c.institution_id == ledger['institution_id'], fact.c.trade_type_raw.in_(methods)]
        conditions.extend(fact.c[name] == value for name, value in values.items() if name != 'trade_type')
        transactions = connection.execute(select(
            fact.c.system_trace_no, fact.c.system_reference_no, fact.c.payment_type_id, fact.c.trade_amount
        ).where(*conditions)).mappings().all()
        verify_payment_groups(summaries, transactions)
    return dict(projection_collision_rows=sum(identities[digest] - 1 for digest in colliding),
                verification_policy=POLICY if colliding else 'not_required',
                transaction_batch_id=transaction_batch_id,
                verified_collision_groups=len(projection_scopes),
                verified_measures=['order_count', 'order_amount'] if colliding else [])
