"""Explicit startup qualification facts. Import/construction performs no I/O."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import importlib.util
from pathlib import Path
import re
import stat
from types import ModuleType

from sqlalchemy import Connection, Engine, Index, MetaData, Table, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateIndex, CreateTable

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_input import _canonical, _digest
from cardbi.local_validation.settings import LocalSettings
from cardbi.local_validation.storage import (
    AclReader,
    LocalAclEvidence,
    _metadata,
    _no_links,
    _require_acl,
    _profile_acl,
    hold_local_profile,
    preflight_local,
)
from .qualification_files import QualificationUnavailable
from .qualification_grants import worker_grant_fingerprint as _grant_fingerprint
from .membership_shape import qualify_membership_shape


@dataclass(frozen=True, slots=True, repr=False)
class QualificationFacts:
    """Internal validator result, never a public qualification credential."""

    binding_generation: str
    schema_sha256: str
    grants_sha256: str
    current: Callable[[], bool]

    def validate(self) -> None:
        _safe_token(self.binding_generation)
        _digest(self.schema_sha256)
        _digest(self.grants_sha256)
        if not callable(self.current) or self.current() is not True:
            raise QualificationUnavailable()


def _safe_token(value: str) -> None:
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value) is None:
        raise QualificationUnavailable()


class _CapturedSource:
    """Metadata/ACL only, including executable and capability identity. No body reads."""

    def __init__(self, settings: LocalSettings, reader: AclReader) -> None:
        self.reader = reader
        self.settings = settings
        paths = (
            settings.profile_root,
            settings.profile_root / ".smartbiaic",
            settings.profile_root / ".smartbiaic" / "config.json",
            settings.executable,
            settings.capability_profile_path,
        )
        # Hold checks cover ancestor replacement too, without a lifetime native lock.
        expanded = tuple(
            dict.fromkeys(p for path in paths for p in (*reversed(path.parents), path))
        )
        self.facts = tuple((p, self._identity(p)) for p in expanded)
        self.profile_paths = frozenset(paths[:3])
        self.acls = tuple((p, self._acl(p)) for p in paths)

    def _acl(self, path: Path) -> LocalAclEvidence:
        if path in self.profile_paths:
            return _profile_acl(path, self.settings, self.reader)
        return _require_acl(path, self.reader)

    @staticmethod
    def _identity(path: Path) -> tuple[int, ...]:
        details = _metadata(path)  # Still refuses links and Windows reparse points.
        if stat.S_ISDIR(details[5]):
            # Directory contents/mtime change on unrelated sibling writes. Retain
            # object identity and mode; file size/timestamps/link count stay exact.
            return details[0], details[1], details[5]
        return details

    def current(self) -> bool:
        try:
            for path, details in self.facts:
                _no_links(path)
                if self._identity(path) != details:
                    return False
            return all(self._acl(path) == acl for path, acl in self.acls)
        except Exception:
            return False


def _migration_validator() -> ModuleType:
    # Deployment ships the controlled local migration tree with this source.
    # Absence fails qualification; never fall back to a weaker name-only check.
    path = (
        Path(__file__).resolve().parents[4] / "local_migrations/versions/20261026_l03_dashboard.py"
    )
    spec = importlib.util.spec_from_file_location("_qualification_l03_shape", path)
    if spec is None or spec.loader is None:
        raise QualificationUnavailable()
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # l03's closed CHECK grammar predates qualification of l01 timeout bounds.
    # Extend only this privately loaded validator, never the migration source.
    check_shape = module._checks._check_shape
    module._checks._check_shape = lambda sql: check_shape(_qualification_check_sql(sql))
    return module


def _qualification_check_sql(sql: str) -> str:
    """Expand the authored legacy BETWEEN atom without touching string literals."""
    parts = re.split(r"('(?:''|\\.|[^'\\])*')", sql)
    for position in range(0, len(parts), 2):
        parts[position] = re.sub(
            r"(?<![\w`])(`?timeout_seconds`?)\s+BETWEEN\s+60\s+AND\s+3600(?!\w)",
            r"(\1>=60 AND \1<=3600)",
            parts[position],
            flags=re.IGNORECASE,
        )
    return "".join(parts)


def _tables() -> tuple[Table, ...]:
    from cardbi.local_validation.schema import local_metadata
    from .schema import dashboard_metadata
    from .collection_schema import collection_metadata
    from .archive_schema import archive_metadata
    from .local_runs.schema import metadata as local_run_metadata

    if (
        len(dashboard_metadata.tables) != 13
        or len(collection_metadata.tables) != 4
        or len(archive_metadata.tables) != 4
        or len(local_run_metadata.tables) != 3
    ):
        raise QualificationUnavailable()
    return tuple(
        sorted(
            (
                t
                for m in (local_metadata, dashboard_metadata, collection_metadata, archive_metadata,
                          local_run_metadata)
                for t in m.tables.values()
            ),
            key=lambda t: t.name,
        )
    )


def _qualify_lock_columns(connection: Connection) -> None:
    """Additional live prerequisite for the two legacy lock-column exceptions.

    Full table validation precedes this check. Neither column privilege is a row
    predicate: event keys may change under arbitrary SQL; complete=1 may no-op.
    """
    qualify_membership_shape(connection)
    catalog = inspect(connection)
    complete = [c for c in catalog.get_columns("local_input_version") if c["name"] == "complete"]
    event = [c for c in catalog.get_columns("local_event") if c["name"] == "event_id"]
    if (
        len(complete) != 1
        or complete[0]["nullable"]
        or len(event) != 1
        or event[0]["nullable"]
        or catalog.get_pk_constraint("local_event")["constrained_columns"] != ["event_id"]
    ):
        raise QualificationUnavailable()
    quality = [
        c["name"]
        for c in catalog.get_check_constraints("local_input_version")
        if re.sub(r"[\s`()]+", "", c["sqltext"]).casefold()
        == "conflict_count=0andquarantined_count=0andcomplete=1"
    ]
    if len(quality) != 1 or connection.execute(
        text(
            "SELECT ENFORCED FROM information_schema.TABLE_CONSTRAINTS "
            "WHERE CONSTRAINT_SCHEMA=DATABASE() AND TABLE_NAME='local_input_version' "
            "AND CONSTRAINT_NAME=:name AND CONSTRAINT_TYPE='CHECK'"
        ),
        {"name": quality[0]},
    ).scalars().all() != ["YES"]:
        raise QualificationUnavailable()


def _qualification_table(connection: Connection, table: Table) -> Table:
    """Accept optional InnoDB FK indexes only on the registered l01/l02 tables.

    Build a private expectation; keep authored indexes and all constraints intact.
    Migration validation and the canonical schema fingerprint remain unchanged.
    """
    from cardbi.local_validation.schema import local_metadata

    if local_metadata.tables.get(table.key) is not table:
        return table
    supporting = {
        str(fk.name): tuple(link.parent.name for link in fk.elements)
        for fk in table.foreign_key_constraints
    }
    authored = {str(i.name) for i in table.indexes}
    extras: dict[str, tuple[str, ...]] = {}
    seen: set[str] = set()
    for index in inspect(connection).get_indexes(table.name):
        name = str(index["name"])
        if name in seen:
            raise QualificationUnavailable()
        seen.add(name)
        if name in authored or name not in supporting:
            continue  # The full validator still rejects unknown indexes.
        if (
            tuple(index["column_names"]) != supporting[name]
            or index.get("unique") is not False
            or index.get("dialect_options")
            or index.get("column_sorting")
            or set(index) - {"name", "column_names", "unique", "dialect_options", "column_sorting"}
        ):
            raise QualificationUnavailable()
        extras[name] = supporting[name]
    if not extras:
        return table
    metadata = MetaData(naming_convention=local_metadata.naming_convention)
    for legacy in local_metadata.tables.values():
        legacy.to_metadata(metadata)
    compatible = metadata.tables[table.key]
    for name, columns in extras.items():
        Index(name, *(compatible.c[column] for column in columns))
    return compatible


def _database_facts(settings: LocalSettings, engine: Engine) -> tuple[str, str]:
    if engine.url != make_url(settings.worker_dsn):
        raise QualificationUnavailable()
    validator, tables = _migration_validator(), _tables()
    with engine.connect() as connection:
        if connection.dialect.name != "mysql" or (connection.dialect.server_version_info or ())[
            :2
        ] != (8, 4):
            raise QualificationUnavailable()
        identity = connection.execute(
            text("SELECT CURRENT_USER(), CURRENT_ROLE(), DATABASE()")
        ).one()
        database = make_url(settings.worker_dsn).database
        if (
            str(identity[0]).split("@", 1)[0] != "cardbi_local_worker"
            or identity[1] != "NONE"
            or identity[2] != database
        ):
            raise QualificationUnavailable()
        from cardbi.local_validation.schema import local_version_table

        catalog = inspect(connection)
        names = {t.name for t in tables}
        if set(catalog.get_table_names()) != names | {local_version_table.name}:
            raise QualificationUnavailable()
        # This validates shape, named FKs, checks/enforcement, uniques and indexes;
        # no upgrade/downgrade/create/repair function is called.
        for table in tables:
            validator._assert_table(connection, _qualification_table(connection, table))
        validator._baseline._assert_existing_table(connection, local_version_table)
        _qualify_lock_columns(connection)
        if connection.execute(select(local_version_table.c.version_num)).scalars().all() != [
            "20261105_l06"
        ]:
            raise QualificationUnavailable()
        grants = tuple(
            str(row[0]) for row in connection.execute(text("SHOW GRANTS FOR CURRENT_USER()"))
        )
        grant_hash = _grant_fingerprint(
            grants, str(database), names | {local_version_table.name}, current_user=str(identity[0])
        )
        ddl = tuple(
            (
                t.name,
                str(CreateTable(t).compile(dialect=connection.dialect)),
                tuple(
                    str(CreateIndex(i).compile(dialect=connection.dialect))
                    for i in sorted(t.indexes, key=lambda i: str(i.name))
                ),
            )
            for t in (*tables, local_version_table)
        )
        schema_hash = sha256(
            _canonical(("cardbi.qualification-schema.v1", "20261105_l06", ddl))
        ).hexdigest()
        return schema_hash, grant_hash


def validate_qualification(
    settings: LocalSettings,
    engine: Engine,
    actor: Principal,
    worker_ref: str,
    reader: AclReader,
) -> QualificationFacts:
    """Explicit local startup only. Never logs in, launches CLI or queries source data."""
    settings.__post_init__()
    actor.__post_init__()
    _safe_token(worker_ref)
    if actor.role is not ApplicationRole.ADMINISTRATOR or not actor.institution_ids:
        raise QualificationUnavailable()
    preflight = preflight_local(settings, acl_reader=reader)
    if preflight.local_ready is not True:
        raise QualificationUnavailable()
    with hold_local_profile(settings, acl_reader=reader) as profile:
        if (
            profile.binding_generation != preflight.binding_generation
            or profile.account_key != "cardbi-v220"
        ):
            raise QualificationUnavailable()
        captured = _CapturedSource(settings, reader)
        schema_hash, grants_hash = _database_facts(settings, engine)
        profile.assert_identity()
        facts = QualificationFacts(
            profile.binding_generation, schema_hash, grants_hash, captured.current
        )
        facts.validate()
        return facts
