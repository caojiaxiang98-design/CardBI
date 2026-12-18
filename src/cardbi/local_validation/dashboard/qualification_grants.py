"""Closed effective grants for the legacy plus dashboard combined Worker.

No provisioning, SQL execution, role discovery or grant inference from table names.
Column exceptions confer column SQL capability, never row predicates/immutability.
"""

from hashlib import sha256
import re
from types import MappingProxyType

from cardbi.contracts.report_input import _canonical
from .qualification_files import QualificationUnavailable

_SELECT = frozenset({"SELECT"})
_INSERT = frozenset({"SELECT", "INSERT"})
_UPDATE = frozenset({"SELECT", "UPDATE"})
_WRITE = frozenset({"SELECT", "INSERT", "UPDATE"})

WORKER_TABLE_GRANTS = MappingProxyType(
    {
        "local_alembic_version": _SELECT,
        "local_artifact": _INSERT,
        "local_control_request": _WRITE,
        "local_control_value": _INSERT,
        "local_event": _INSERT,
        "local_input_member": _INSERT,
        "local_input_version": _INSERT,
        "local_job": _WRITE,
        "local_job_filter": _WRITE,
        "local_job_unit": _WRITE,
        "local_launch_event": _INSERT,
        "local_ods_row_version": _INSERT,
        "local_plan": _WRITE,
        "local_report_pointer": _WRITE,
        "local_report_snapshot": _WRITE,
        "local_snapshot_input": _INSERT,
        "local_source_attempt": _WRITE,
        "local_source_unit": _WRITE,
        "local_dashboard_archive": _SELECT,
        "local_dashboard_archive_audit": _SELECT,
        "local_dashboard_archive_filter": _SELECT,
        "local_dashboard_archive_institution": _SELECT,
        "local_dashboard_bucket": _INSERT,
        "local_dashboard_build": _WRITE,
        "local_dashboard_build_dependency": _INSERT,
        "local_dashboard_build_freeze": _INSERT,
        "local_dashboard_build_input": _INSERT,
        "local_dashboard_build_institution": _INSERT,
        "local_dashboard_cell": _INSERT,
        "local_dashboard_collection_institution": _SELECT,
        "local_dashboard_collection_request": _UPDATE,
        "local_dashboard_dataset": _INSERT,
        "local_dashboard_dependency": _INSERT,
        "local_dashboard_health_institution": _INSERT,
        "local_dashboard_input": _INSERT,
        "local_dashboard_member": _INSERT,
        "local_dashboard_pointer": _WRITE,
        "local_dashboard_publication": _INSERT,
        "local_dashboard_worker_health": _WRITE,
        "local_dashboard_run_v1": _UPDATE,
        "local_dashboard_run_unit_v1": _UPDATE,
        "local_dashboard_run_event_v1": frozenset({"INSERT"}),
    }
)
WORKER_COLUMN_GRANTS = MappingProxyType(
    {
        "local_event": frozenset({"event_id"}),
        "local_input_version": frozenset({"complete"}),
        "local_dashboard_archive": frozenset(
            {
                "state",
                "lease_owner",
                "lease_generation",
                "lease_expires_at_utc",
                "safe_error",
                "view_sha256",
                "artifact_id",
                "artifact_sha256",
                "byte_count",
                "receipt_id",
                "receipt_sha256",
            }
        ),
    }
)


def _actions(value: str) -> tuple[tuple[str, frozenset[str] | None], ...]:
    tokens, start, depth = [], 0, 0
    for i, char in enumerate(value):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            tokens.append(value[start:i].strip())
            start = i + 1
        if depth not in (0, 1):
            raise QualificationUnavailable()
    tokens.append(value[start:].strip())
    if depth or len(tokens) > 8:
        raise QualificationUnavailable()
    result = []
    for token in tokens:
        match = re.fullmatch(r"(SELECT|INSERT|UPDATE)(?:\s*\(([^()]*)\))?", token)
        if match is None:
            raise QualificationUnavailable()
        action, raw = match.groups()
        columns = None
        if raw is not None:
            parts = [p.strip() for p in raw.split(",")]
            if (
                action != "UPDATE"
                or not parts
                or len(parts) > 32
                or any(re.fullmatch(r"`[a-z][a-z0-9_]*`", p) is None for p in parts)
            ):
                raise QualificationUnavailable()
            columns = frozenset(p[1:-1] for p in parts)
            if len(columns) != len(parts):
                raise QualificationUnavailable()
        result.append((action, columns))
    return tuple(result)


def worker_grant_fingerprint(
    rows: tuple[str, ...],
    database: str,
    names: set[str],
    *,
    current_user: str | None = None,
) -> str:
    """Validate exact effective table/column unions; SHOW GRANTS is inspection only."""
    if names != set(WORKER_TABLE_GRANTS) or type(rows) is not tuple or not 0 < len(rows) <= 256:
        raise QualificationUnavailable()
    tables: dict[str, set[str]] = {n: set() for n in names}
    columns: dict[str, set[str]] = {n: set() for n in WORKER_COLUMN_GRANTS}
    identity = current_user
    for row in rows:
        if type(row) is not str or len(row) > 8192:
            raise QualificationUnavailable()
        match = re.fullmatch(
            r"GRANT (.+) ON (\*|`[^`]+`)\.(\*|`[^`]+`) TO (?:(?:`([^`]+)`@`([^`]+)`)|(?:'([^']+)'@'([^']+)'))",
            row,
        )
        if match is None:
            raise QualificationUnavailable()
        actions, schema, table, back_user, back_host, quote_user, quote_host = match.groups()
        user, host = back_user or quote_user, back_host or quote_host
        actual = user + "@" + host
        if user != "cardbi_local_worker" or identity is not None and actual != identity:
            raise QualificationUnavailable()
        identity = actual
        if actions == "USAGE" and schema == table == "*":
            continue
        if schema != "`" + database + "`" or table == "*" or table[1:-1] not in names:
            raise QualificationUnavailable()
        name = table[1:-1]
        for action, selected in _actions(actions):
            if selected is None:
                if action not in WORKER_TABLE_GRANTS[name]:
                    raise QualificationUnavailable()
                tables[name].add(action)
            else:
                if name not in WORKER_COLUMN_GRANTS or not selected <= WORKER_COLUMN_GRANTS[name]:
                    raise QualificationUnavailable()
                columns[name].update(selected)
    if any(frozenset(tables[n]) != expected for n, expected in WORKER_TABLE_GRANTS.items()) or any(
        frozenset(columns[n]) != expected for n, expected in WORKER_COLUMN_GRANTS.items()
    ):
        raise QualificationUnavailable()
    normalized = (
        tuple((n, tuple(sorted(v))) for n, v in sorted(tables.items())),
        tuple((n, "UPDATE", tuple(sorted(v))) for n, v in sorted(columns.items())),
    )
    return sha256(
        _canonical(("cardbi.combined-dashboard-worker-grants.v1", database, identity, normalized))
    ).hexdigest()
