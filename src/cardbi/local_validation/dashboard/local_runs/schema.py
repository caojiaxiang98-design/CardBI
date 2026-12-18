"""NONFORMAL observed-file ledger. Metadata only; never creates tables on import."""

from sqlalchemy import (CheckConstraint, Column, Date, ForeignKey, Index, JSON,
                        MetaData, Table, UniqueConstraint)
from sqlalchemy.dialects.mysql import BIGINT, INTEGER, VARCHAR

from cardbi.local_validation.schema import UTCDateTime

metadata = MetaData()


def _s(name: str, size: int = 32, *, nullable: bool = False,
       primary_key: bool = False) -> Column[str]:
    return Column(name, VARCHAR(size, collation="utf8mb4_0900_bin"),
                  nullable=nullable, primary_key=primary_key)


def _table(name: str, *items: object) -> Table:
    return Table(name, metadata, *items, mysql_engine="InnoDB",  # type: ignore[arg-type]
                 mysql_charset="utf8mb4", mysql_collate="utf8mb4_0900_bin")


runs = _table(
    "local_dashboard_run_v1", _s("run_id", primary_key=True), _s("actor_ref", 128),
    _s("idempotency_key_sha256", 64), _s("payload_sha256", 64),
    Column("window_start", Date, nullable=False), Column("window_end", Date, nullable=False),
    Column("institution_ids", JSON, nullable=False), _s("state", 16),
    _s("owner", 32, nullable=True), Column("fence", BIGINT(unsigned=True), nullable=False),
    Column("lease_seconds", INTEGER(unsigned=True), nullable=False),
    Column("lease_expires_at_utc", UTCDateTime(), nullable=True),
    Column("created_at_utc", UTCDateTime(), nullable=False),
    Column("updated_at_utc", UTCDateTime(), nullable=False), _s("report_id", 64, nullable=True),
    _s("safe_error", 64, nullable=True), _s("parent_run_id", nullable=True),
    UniqueConstraint("actor_ref", "idempotency_key_sha256", name="uq_ldrun_actor_key"),
    CheckConstraint("state IN ('queued','running','ready','failed','unknown')",
                    name="ck_ldrun_state"),
    CheckConstraint("window_start<=window_end", name="ck_ldrun_window"),
    CheckConstraint("lease_seconds>=5 AND lease_seconds<=300", name="ck_ldrun_lease_seconds"),
    CheckConstraint("(state='running' AND owner IS NOT NULL AND lease_expires_at_utc IS NOT NULL)"
                    " OR (state<>'running' AND owner IS NULL AND lease_expires_at_utc IS NULL)",
                    name="ck_ldrun_lease"),
    CheckConstraint("state<>'ready' OR report_id IS NOT NULL", name="ck_ldrun_ready"),
    Index("ix_ldrun_claim", "state", "created_at_utc", "run_id"),
    Index("ix_ldrun_actor", "actor_ref", "created_at_utc"),
)
units = _table(
    "local_dashboard_run_unit_v1", _s("unit_id", primary_key=True),
    Column("run_id", VARCHAR(32, collation="utf8mb4_0900_bin"),
           ForeignKey(runs.c.run_id, name="fk_ldunit_run"), nullable=False),
    _s("attempt_id"), _s("institution_id", 128), Column("business_date", Date, nullable=False),
    _s("state", 16), _s("prior_attempt_id", nullable=True),
    _s("reused_attempt_id", nullable=True), _s("raw_sha256", 64, nullable=True),
    _s("safe_error", 64, nullable=True), Column("source_slot", INTEGER, nullable=True),
    Column("reserved_at_utc", UTCDateTime(), nullable=True),
    UniqueConstraint("attempt_id", name="uq_ldunit_attempt"),
    UniqueConstraint("run_id", "institution_id", "business_date", name="uq_ldunit_scope"),
    UniqueConstraint("institution_id", "business_date", "source_slot", name="uq_ldunit_slot"),
    CheckConstraint("state IN ('pending','reserved','reused','ready','failed','unknown')",
                    name="ck_ldunit_state"),
    CheckConstraint("source_slot IS NULL OR source_slot=1", name="ck_ldunit_slot"),
    CheckConstraint("state<>'reserved' OR (source_slot=1 AND reserved_at_utc IS NOT NULL)",
                    name="ck_ldunit_reserved"),
    CheckConstraint("(state<>'ready' AND state<>'reused') OR raw_sha256 IS NOT NULL",
                    name="ck_ldunit_raw"),
)
events = _table(
    "local_dashboard_run_event_v1", _s("event_id", primary_key=True),
    Column("run_id", VARCHAR(32, collation="utf8mb4_0900_bin"),
           ForeignKey(runs.c.run_id, name="fk_ldevent_run"), nullable=False),
    Column("unit_id", VARCHAR(32, collation="utf8mb4_0900_bin"),
           ForeignKey(units.c.unit_id, name="fk_ldevent_unit"), nullable=True),
    _s("actor_ref", 128), _s("action", 64),
    Column("created_at_utc", UTCDateTime(), nullable=False),
    Index("ix_ldevent_run", "run_id", "created_at_utc"),
    Index("ix_ldevent_unit", "unit_id"),
)
