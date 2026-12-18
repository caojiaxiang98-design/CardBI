"""Bounded aggregate-only latest-publication selection, never publication proof."""

from datetime import datetime

from sqlalchemy import Engine, Select, exists, select
from sqlalchemy.exc import SQLAlchemyError

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SafeCode, _digest, _reject, _utc
from cardbi.local_validation.contracts import LOCAL_INSTITUTIONS
from .schema import (
    local_dashboard_dataset as dataset,
    local_dashboard_input as inputs,
    local_dashboard_pointer as pointer,
    local_dashboard_publication as publication,
)


def latest_snapshot_statement(actor: Principal, now: datetime) -> Select[tuple[str]]:
    actor.__post_init__()
    _utc(now)
    if not set(actor.institution_ids) <= set(LOCAL_INSTITUTIONS):
        _reject(SafeCode.UNAUTHORIZED)
    outside = exists(
        select(inputs.c.input_version_id).where(
            inputs.c.snapshot_id == pointer.c.snapshot_id,
            inputs.c.institution_id.not_in(actor.institution_ids),
        )
    ).correlate(pointer)
    return (
        select(pointer.c.snapshot_id)
        .select_from(
            pointer.join(publication, publication.c.snapshot_id == pointer.c.snapshot_id).join(
                dataset, dataset.c.snapshot_id == pointer.c.snapshot_id
            )
        )
        .where(
            pointer.c.actor_ref == actor.actor_ref,
            publication.c.actor_ref == actor.actor_ref,
            dataset.c.actor_ref == actor.actor_ref,
            pointer.c.scope_sha256 == publication.c.scope_sha256,
            pointer.c.scope_sha256 == dataset.c.scope_sha256,
            pointer.c.generation == publication.c.generation,
            publication.c.dataset_sha256 == dataset.c.dataset_sha256,
            publication.c.published_at_utc <= now,
            dataset.c.created_at_utc <= now,
            dataset.c.expires_at_utc > now,
            ~outside,
        )
        .order_by(publication.c.published_at_utc.desc(), pointer.c.snapshot_id)
        .limit(1)
    )


class MySqlDashboardLatest:
    def __init__(self, engine: Engine) -> None:
        if engine.dialect.name != "mysql":
            _reject()
        self._engine = engine

    def latest_snapshot(self, actor: Principal, now: datetime) -> str | None:
        statement = latest_snapshot_statement(actor, now)
        try:
            with self._engine.connect() as connection:
                identity = connection.execute(statement).scalar_one_or_none()
        except SQLAlchemyError:
            _reject(SafeCode.SOURCE_UNAVAILABLE)
        if identity is not None:
            _digest(identity)
        return identity
