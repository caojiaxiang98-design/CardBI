"""Revision10-only durable routine/grant recovery, never business evidence.

Writers must be stopped. The committed journal precedes the first routine DROP;
it is retained through verified completion and removed only by safe downgrade.
"""

import hashlib
import json
import re

import sqlalchemy as sa

TABLE = "p0_routine_install_journal"
DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
 revision varchar(32) NOT NULL PRIMARY KEY,
 direction varchar(16) NOT NULL,
 target_sha256 char(64) NOT NULL,
 snapshot_sha256 char(64) NOT NULL,
 snapshot longtext NOT NULL,
 status varchar(16) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin"""


def body(sql):
    return normalize(
        re.split(
            r"SQL SECURITY DEFINER\s+(?:READS SQL DATA|MODIFIES SQL DATA)\s+", sql, maxsplit=1
        )[1]
    )


def normalize(definition):
    return re.sub(r"_utf8mb4(?='[\x20-\x7e]*?')", "", definition.replace("\r\n", "\n").strip())


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def target_digest(targets):
    return digest("\n".join(f"{name}:{digest(body(sql))}" for name, sql in sorted(targets.items())))


def grant_sql(routine, user, host, privileges):
    if not re.fullmatch(r"[a-z0-9_]+", routine):
        raise RuntimeError("Noncanonical routine")
    if not all(isinstance(v, str) and re.fullmatch(r"[^'\\\x00-\x1f]+", v) for v in (user, host)):
        raise RuntimeError("Noncanonical routine grantee")
    values = set(privileges.split(","))
    if not values or values - {"Execute", "Alter Routine", "Grant"}:
        raise RuntimeError("Unknown routine privilege")
    actions = [
        sql
        for value, sql in (("Execute", "EXECUTE"), ("Alter Routine", "ALTER ROUTINE"))
        if value in values
    ]
    if not actions:
        raise RuntimeError("Routine grant has no privilege")
    suffix = " WITH GRANT OPTION" if "Grant" in values else ""
    return f"GRANT {', '.join(actions)} ON PROCEDURE {routine} TO '{user}'@'{host}'{suffix}"


def install_routines(journal, targets, direction):
    grants = journal.snapshot(targets, direction)
    # Validate the complete snapshot before any destructive DDL.
    for row in grants:
        grant_sql(*row)
    for name, sql in targets.items():
        journal.ddl(f"DROP PROCEDURE IF EXISTS {name}")
        journal.ddl(sql)
        for routine, user, host, privileges in grants:
            if routine == name or (
                name in {"rebind_p0_execution_intent", "inspect_p0_rebound_intent"}
                and routine == "record_p0_managed_node_approval"
            ):
                journal.ddl(grant_sql(name, user, host, privileges))
    if direction == "downgrade":
        for name in ("rebind_p0_execution_intent", "inspect_p0_rebound_intent"):
            journal.ddl(f"DROP PROCEDURE IF EXISTS {name}")
    journal.complete()


class MySqlRoutineJournal:
    def __init__(self, bind, authored):
        self.bind = bind
        self.authored = authored

    def _catalog(self):
        return {
            row[0]: (row[1], row[2], row[3], row[4])
            for row in self.bind.exec_driver_sql(
                "SELECT ROUTINE_NAME,ROUTINE_DEFINITION,DEFINER,SECURITY_TYPE,SQL_DATA_ACCESS "
                "FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=DATABASE() "
                "AND (LOCATE('p0',ROUTINE_NAME)>0 OR ROUTINE_NAME='record_smartbi_source_effect_resolution')"
            )
        }

    def _grants(self):
        return [
            tuple(row)
            for row in self.bind.exec_driver_sql(
                "SELECT Routine_name,User,Host,CAST(Proc_priv AS CHAR) FROM mysql.procs_priv "
                "WHERE Db=DATABASE() AND Routine_type='PROCEDURE' ORDER BY Routine_name,User,Host"
            )
            if row[0] in self.authored
        ]

    def _validate_catalog(self, targets, original=None):
        current_user = self.bind.exec_driver_sql("SELECT CURRENT_USER()").scalar_one()
        allowed_definers = {"cardbi_p0_definer@%"}
        if (
            current_user == "cardbi_test@%"
            and self.bind.exec_driver_sql("SELECT DATABASE()").scalar_one() == "cardbi_test"
        ):
            allowed_definers.add(current_user)
        catalog = self._catalog()
        if set(catalog) - set(self.authored):
            raise RuntimeError("Unexpected P0 routine in recovery catalog")
        for name, (definition, definer, security, access) in catalog.items():
            allowed = self.authored[name]
            normalized = normalize(definition) if definition else ""
            if normalized not in {body(sql) for sql in allowed}:
                raise RuntimeError("Unauthored P0 routine in recovery catalog")
            matched = [sql for sql in allowed if body(sql) == normalized]
            if (
                security != "DEFINER"
                or definer not in allowed_definers
                or not any(
                    re.search(r"SQL SECURITY DEFINER\s+" + re.escape(access) + r"\s", sql)
                    for sql in matched
                )
            ):
                raise RuntimeError("P0 routine metadata differs from authored definition")
        if original is None:
            # A fresh snapshot may only start from a complete authored inventory.
            legacy_names = set(self.authored) - {
                "rebind_p0_execution_intent",
                "inspect_p0_rebound_intent",
            }
            if set(catalog) not in (legacy_names, set(self.authored)):
                raise RuntimeError("Incomplete P0 inventory without recovery journal")
            for candidate in (0,) if set(catalog) == legacy_names else (-1,):
                if all(
                    body(self.authored[name][candidate]) == normalize(values[0])
                    for name, values in catalog.items()
                ):
                    break
            else:
                raise RuntimeError("Mixed P0 inventory without recovery journal")
        else:
            for name, values in catalog.items():
                expected = {
                    original.get(name),
                    digest(body(targets[name])) if name in targets else None,
                }
                if digest(normalize(values[0])) not in expected:
                    raise RuntimeError("P0 recovery body is outside recorded transition")
        return {name: digest(normalize(values[0])) for name, values in catalog.items()}

    def snapshot(self, targets, direction):
        self.targets = targets
        self.direction = direction
        self.bind.exec_driver_sql(DDL)
        row = (
            self.bind.execute(sa.text(f"SELECT * FROM {TABLE} WHERE revision='20261013_10'"))
            .mappings()
            .one_or_none()
        )
        row_count = self.bind.exec_driver_sql(f"SELECT COUNT(*) FROM {TABLE}").scalar_one()
        if row_count != (1 if row else 0):
            raise RuntimeError("Unexpected routine recovery journal rows")
        if row and row["status"] not in {"pending", "complete"}:
            raise RuntimeError("Invalid routine recovery status")
        if row and (row["status"] == "pending" or row["direction"] == direction):
            if row["direction"] != direction or row["target_sha256"] != target_digest(targets):
                raise RuntimeError("Different routine transition already journaled")
            if digest(row["snapshot"]) != row["snapshot_sha256"]:
                raise RuntimeError("Routine recovery snapshot checksum mismatch")
            data = json.loads(row["snapshot"])
            legacy_names = set(self.authored) - {
                "rebind_p0_execution_intent",
                "inspect_p0_rebound_intent",
            }
            source_names = (
                legacy_names
                if direction == "upgrade" or set(data["bodies"]) == legacy_names
                else set(self.authored)
            )
            source_index = 0 if source_names == legacy_names else -1
            if (
                set(data["bodies"]) != source_names
                or any(
                    recorded != digest(body(self.authored[name][source_index]))
                    for name, recorded in data["bodies"].items()
                )
                or any(grant[0] not in source_names for grant in data["grants"])
            ):
                raise RuntimeError("Routine recovery source is not the authored inventory")
            self._validate_catalog(targets, data["bodies"])
            if row["status"] == "complete":
                actual = self._validate_catalog(
                    targets, {name: digest(body(sql)) for name, sql in targets.items()}
                )
                if set(actual) != set(targets):
                    raise RuntimeError("Completed routine journal has incomplete targets")
        else:
            bodies = self._validate_catalog(targets)
            if row is None:
                installed = self.bind.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one()
                source_index = 0 if installed == "20261009_09" else -1
                source_names = set(self.authored)
                if installed == "20261009_09":
                    source_names -= {"rebind_p0_execution_intent", "inspect_p0_rebound_intent"}
                expected_revision = {"upgrade": "20261009_09", "downgrade": "20261013_10"}.get(
                    direction
                )
                if installed != expected_revision or bodies != {
                    name: digest(body(self.authored[name][source_index])) for name in source_names
                }:
                    raise RuntimeError(
                        "Empty routine journal requires revision-matched authored inventory"
                    )
            data = {"bodies": bodies, "grants": self._grants()}
            for grant in data["grants"]:
                grant_sql(*grant)
            snapshot = json.dumps(data, sort_keys=True, separators=(",", ":"))
            self.bind.execute(sa.text(f"DELETE FROM {TABLE} WHERE revision='20261013_10'"))
            self.bind.execute(
                sa.text(
                    f"INSERT INTO {TABLE} VALUES "
                    "('20261013_10',:direction,:target,:checksum,:snapshot,'pending')"
                ),
                {
                    "direction": direction,
                    "target": target_digest(targets),
                    "checksum": digest(snapshot),
                    "snapshot": snapshot,
                },
            )
            # Explicit SQL COMMIT is intentional: Alembic's outer transaction is
            # not a MySQL DDL transaction. Never drop a routine before this point.
            self.bind.exec_driver_sql("COMMIT")
        self.grants = data["grants"]
        return self.grants

    def ddl(self, sql):
        self.bind.execute(sa.text(sql))

    def complete(self):
        self._validate_catalog(
            self.targets, {name: digest(body(sql)) for name, sql in self.targets.items()}
        )
        actual = self._catalog()
        if set(actual) != set(self.targets) or any(
            normalize(actual[name][0]) != body(sql) for name, sql in self.targets.items()
        ):
            raise RuntimeError("Routine install did not converge")
        current = {(r, u, h): set(p.split(",")) for r, u, h, p in self._grants()}
        for name in self.targets:
            for routine, user, host, privileges in self.grants:
                if routine == name or (
                    name in {"rebind_p0_execution_intent", "inspect_p0_rebound_intent"}
                    and routine == "record_p0_managed_node_approval"
                ):
                    if current.get((name, user, host)) != set(privileges.split(",")):
                        raise RuntimeError("Routine grant restore did not converge")
        self.bind.exec_driver_sql(
            f"UPDATE {TABLE} SET status='complete' WHERE revision='20261013_10'"
        )
        self.bind.exec_driver_sql("COMMIT")
