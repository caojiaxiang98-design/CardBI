"""Additive imports fill missing fields without replacing validated values."""
import importlib.util
from decimal import Decimal

import pytest
from sqlalchemy import Column, Integer, LargeBinary, MetaData, Numeric, Table, create_engine, insert, select


def test_additive_reconciliation_keeps_zero_and_checks_conflicts():
    spec = importlib.util.spec_from_file_location(
        "scoped_source_reconcile", "ops/local-validation/scoped_source_reconcile.py"
    )
    reconcile = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reconcile)
    engine = create_engine("sqlite://")
    metadata = MetaData()
    fact = Table(
        "facts", metadata,
        Column("row_version_id", Integer, primary_key=True),
        Column("row_hash", LargeBinary, nullable=False),
        Column("tip_amount", Numeric(24, 2)),
    )
    metadata.create_all(engine)
    scope = fact.c.row_version_id == 1
    records = [{"row_hash": b"evidence", "tip_amount": Decimal("0.00")}]
    fields = ("tip_amount",)
    with engine.begin() as connection:
        connection.execute(insert(fact).values(row_version_id=1, row_hash=b"evidence"))
        assert reconcile.reconcile_additive_fields(connection, fact, scope, records, fields) == 1
        assert reconcile.reconcile_additive_fields(connection, fact, scope, records, fields) == 0
        records[0]["tip_amount"] = Decimal("1.20")
        with pytest.raises(ValueError, match="differ"):
            reconcile.reconcile_additive_fields(connection, fact, scope, records, fields)
        assert connection.execute(select(fact.c.tip_amount).where(scope)).scalar_one() == Decimal("0.00")
