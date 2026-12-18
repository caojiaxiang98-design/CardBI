"""Persist collection jobs and scoped progress in MySQL."""

from datetime import UTC, date, datetime
import hashlib
import json
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

metadata = sa.MetaData()
jobs = sa.Table(
    "collection_job", metadata,
    sa.Column("id", sa.String(32), primary_key=True),
    sa.Column("start_date", sa.Date(), nullable=False),
    sa.Column("end_date", sa.Date(), nullable=False),
    sa.Column("config_digest", sa.String(64), nullable=False),
    sa.Column("request_digest", sa.String(64), nullable=False, index=True),
    sa.Column("created_at", sa.DateTime(), nullable=False, index=True),
    sa.Column("retry_of", sa.String(32), sa.ForeignKey("collection_job.id")),
)
units = sa.Table(
    "collection_unit", metadata,
    sa.Column("id", sa.String(32), primary_key=True),
    sa.Column("job_id", sa.String(32), sa.ForeignKey("collection_job.id"), nullable=False),
    sa.Column("position", sa.Integer(), nullable=False),
    sa.Column("parameters", sa.JSON(), nullable=False),
    sa.Column("status", sa.String(24), nullable=False),
    sa.Column("result", sa.JSON()),
    sa.Column("resolved_at", sa.DateTime()),
    sa.Column("updated_at", sa.DateTime(), nullable=False),
    sa.UniqueConstraint("job_id", "position", name="uq_collection_unit_position"),
    sa.Index("ix_collection_unit_status", "status", "resolved_at"),
)
ACTIVE = ("count", "export", "validate", "persist")
PENDING = ("queued", *ACTIVE)
TERMINAL = ("completed", "no_records", "failed", "needs_review")


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class Queue:
    def __init__(self, engine: Engine):
        self.engine = engine

    def create(self, start: date, end: date, digest: str, plans: list[dict[str, Any]]) -> str:
        with self.engine.begin() as con:
            return self._create(con, start, end, digest, plans)

    def _create(self, con: Connection, start: date, end: date, digest: str,
                plans: list[dict[str, Any]], parent: str | None = None) -> str:
        request_digest = hashlib.sha256(json.dumps([digest, plans], sort_keys=True).encode()).hexdigest()
        if parent is None:
            active = con.execute(sa.select(jobs.c.id).where(
                jobs.c.request_digest == request_digest,
                sa.exists(sa.select(1).where(units.c.job_id == jobs.c.id, units.c.status.in_(PENDING))),
            ).order_by(jobs.c.created_at).limit(1)).scalar_one_or_none()
            if isinstance(active, str):
                return active
        key = uuid4().hex
        timestamp = now()
        con.execute(jobs.insert().values(id=key, start_date=start, end_date=end,
                    config_digest=digest, request_digest=request_digest, created_at=timestamp,
                    retry_of=parent))
        con.execute(units.insert(), [
            dict(id=uuid4().hex, job_id=key, position=i, parameters=p,
                 status="queued", updated_at=timestamp) for i, p in enumerate(plans)
        ])
        return key

    def list_recent(self, limit: int) -> list[dict[str, Any]]:
        with self.engine.connect() as con:
            return [dict(row) for row in con.execute(
                sa.select(jobs.c.id, jobs.c.start_date, jobs.c.end_date, jobs.c.created_at,
                          jobs.c.retry_of).order_by(jobs.c.created_at.desc(), jobs.c.id).limit(limit)
            ).mappings()]

    def get(self, job: str) -> dict[str, Any] | None:
        with self.engine.connect() as con:
            entry = con.execute(sa.select(jobs).where(jobs.c.id == job)).mappings().one_or_none()
            if entry is None:
                return None
            results = [dict(row) for row in con.execute(sa.select(units).where(
                units.c.job_id == job).order_by(units.c.position)).mappings()]
        summary = {
            "total": len(results),
            "queued": sum(row["status"] == "queued" for row in results),
            "running": sum(row["status"] in ACTIVE for row in results),
            **{state: sum(row["status"] == state for row in results) for state in TERMINAL},
        }
        return dict(entry, units=results, progress=summary)

    def recover(self) -> None:
        with self.engine.begin() as con:
            con.execute(units.update().where(units.c.status.in_(ACTIVE)).values(
                status="needs_review", updated_at=now(), result={"error": "backend_interrupted"}))

    def claim(self) -> dict[str, Any] | None:
        # Only the backend session that holds the database executor lock may call this.
        with self.engine.begin() as con:
            profile = units.c.parameters["profile"].as_string()
            blocked = con.execute(sa.select(profile).where(
                units.c.status == "needs_review", units.c.resolved_at.is_(None)
            ).distinct()).scalars().all()
            row = con.execute(sa.select(units, jobs.c.config_digest).join(jobs).where(
                units.c.status == "queued", profile.not_in(blocked)
            ).order_by(jobs.c.created_at, jobs.c.id, units.c.position).limit(1).with_for_update()
            ).mappings().one_or_none()
            if row is None:
                return None
            con.execute(units.update().where(units.c.id == row["id"]).values(
                status="count", updated_at=now()))
            return dict(row, status="count")

    def finish(self, unit: str, state: str, result: dict[str, Any] | None = None) -> None:
        values: dict[str, Any] = {"status": state, "updated_at": now()}
        if result is not None:
            values["result"] = result
        with self.engine.begin() as con:
            con.execute(units.update().where(
                units.c.id == unit, units.c.status.in_(ACTIVE)
            ).values(**values))

    def retry(self, job: str, selected: list[str], confirmed_source_idle: bool) -> str:
        with self.engine.begin() as con:
            parent = con.execute(sa.select(jobs).where(jobs.c.id == job).with_for_update()).mappings().one_or_none()
            if parent is None:
                raise LookupError(job)
            rows = con.execute(sa.select(units).where(
                units.c.job_id == job, units.c.id.in_(selected)
            ).order_by(units.c.position).with_for_update()).mappings().all()
            if len(rows) != len(selected) or any(
                row["status"] not in ("failed", "needs_review") or row["resolved_at"] for row in rows
            ):
                raise ValueError("Only unresolved failed units may be retried")
            if any(row["status"] == "needs_review" for row in rows) and not confirmed_source_idle:
                raise ValueError("Confirm the upstream request is idle before retry")
            con.execute(units.update().where(units.c.id.in_(selected)).values(resolved_at=now()))
            return self._create(con, parent["start_date"], parent["end_date"], parent["config_digest"],
                                [row["parameters"] for row in rows], job)
