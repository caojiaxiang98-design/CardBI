"""Read-only conservative dashboard dependency closure, never cleanup authority."""

from sqlalchemy import Connection, select
from .schema import (
    local_dashboard_input,
    local_dashboard_build_input,
    local_dashboard_build_freeze,
    local_dashboard_build_dependency,
)


def dashboard_build_dependencies(
    connection: Connection, input_version_id: str
) -> tuple[str, ...] | None:
    """Freeze references protect input/RAW before a dataset candidate exists.

    These are BUILD identities, never fabricated snapshot IDs. Unknown schema or
    unreadable freeze domain means retain, including no known candidate references.
    """
    try:
        # Require the whole freeze domain to be readable/deployed, even before
        # any candidate or input reference exists. LIMIT 0 performs no row scan.
        for table in (local_dashboard_build_freeze, local_dashboard_build_dependency):
            connection.execute(select(table.c.build_id).limit(0))
        rows = (
            connection.execute(
                select(local_dashboard_build_input.c.build_id).where(
                    local_dashboard_build_input.c.input_version_id == input_version_id
                )
            )
            .scalars()
            .all()
        )
        return tuple(sorted(set(rows)))
    except Exception:
        return None


def dashboard_input_dependencies(
    connection: Connection, input_version_id: str
) -> tuple[str, ...] | None:
    """None means unknown/not deployed: callers MUST retain the input.

    Even unpublished/staged references are retained. No expiry-based deletion is
    inferred here; eventual cleanup needs its own authenticated dependency closure.
    """
    try:
        rows = (
            connection.execute(
                select(local_dashboard_input.c.snapshot_id).where(
                    local_dashboard_input.c.input_version_id == input_version_id
                )
            )
            .scalars()
            .all()
        )
        return tuple(sorted(set(rows)))
    except Exception:
        return None
