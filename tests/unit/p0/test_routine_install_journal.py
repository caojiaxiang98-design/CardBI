"""Routine DDL loses grants immediately; retries must use the original journal."""

import pytest
from unittest.mock import MagicMock

from migrations.sql.p0_revision10 import render_routines
from migrations.sql.p0_routine_install import MySqlRoutineJournal, body, digest


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_mysql_journal_commits_original_snapshot_before_ddl_and_reuses_it(monkeypatch, direction):
    old, new = render_routines(legacy=True), render_routines()
    source, target = (old, new) if direction == "upgrade" else (new, old)
    authored = {name: [old[name], sql] if name in old else [sql] for name, sql in new.items()}
    original = [["validate_p0_source_start", "operator", "%", "Execute,Grant"]]
    durable = {"row": None, "commits": 0}
    bind = MagicMock()

    def execute(statement, parameters=None):
        sql = str(statement)
        result = MagicMock()
        if sql.startswith("SELECT"):
            result.mappings.return_value.one_or_none.return_value = durable["row"]
        elif sql.startswith("DELETE"):
            durable["row"] = None
        elif sql.startswith("INSERT"):
            durable["row"] = {
                "revision": "20261013_10",
                "direction": parameters["direction"],
                "target_sha256": parameters["target"],
                "snapshot_sha256": parameters["checksum"],
                "snapshot": parameters["snapshot"],
                "status": "pending",
            }
        else:
            pytest.fail("unexpected journal DML")
        return result

    def driver(sql):
        assert not sql.startswith("DROP")
        result = MagicMock()
        if "COUNT(*)" in sql:
            result.scalar_one.return_value = int(durable["row"] is not None)
        elif "version_num" in sql:
            result.scalar_one.return_value = (
                "20261009_09" if direction == "upgrade" else "20261013_10"
            )
        if sql == "COMMIT":
            durable["commits"] += 1
        return result

    bind.execute.side_effect = execute
    bind.exec_driver_sql.side_effect = driver
    bodies = {name: digest(body(sql)) for name, sql in source.items()}
    first = MySqlRoutineJournal(bind, authored)
    monkeypatch.setattr(first, "_validate_catalog", lambda *args: bodies)
    monkeypatch.setattr(first, "_grants", lambda: original)
    assert first.snapshot(target, direction) == original
    assert durable["commits"] == 1
    # New process after DROP: live grants are gone, not a valid source snapshot.
    restarted = MySqlRoutineJournal(bind, authored)
    monkeypatch.setattr(restarted, "_validate_catalog", lambda *args: {})
    monkeypatch.setattr(
        restarted, "_grants", lambda: pytest.fail("must not resnapshot lost grants")
    )
    assert restarted.snapshot(target, direction) == original
    durable["row"]["snapshot"] += " "
    with pytest.raises(RuntimeError, match="checksum"):
        restarted.snapshot(target, direction)


def test_catalog_mixture_requires_journal_and_rejects_unreviewed_body(monkeypatch):
    old, new = render_routines(legacy=True), render_routines()
    authored = {name: [old[name], sql] if name in old else [sql] for name, sql in new.items()}
    catalog = {
        name: (
            body(sql),
            "cardbi_p0_definer@%",
            "DEFINER",
            "READS SQL DATA"
            if "SQL SECURITY DEFINER READS SQL DATA" in sql
            else "MODIFIES SQL DATA",
        )
        for name, sql in old.items()
    }
    changed = next(name for name in old if body(old[name]) != body(new[name]))
    catalog[changed] = (body(new[changed]), *catalog[changed][1:])
    bind = MagicMock()
    bind.exec_driver_sql.return_value.scalar_one.return_value = "cardbi_migration@%"
    journal = MySqlRoutineJournal(bind, authored)
    monkeypatch.setattr(journal, "_catalog", lambda: catalog)
    with pytest.raises(RuntimeError, match="Mixed P0 inventory without"):
        journal._validate_catalog(new)
    original = {name: digest(body(sql)) for name, sql in old.items()}
    journal._validate_catalog(new, original)
    catalog[changed] = ("BEGIN SELECT 'unreviewed'; END", *catalog[changed][1:])
    with pytest.raises(RuntimeError, match="Unauthored"):
        journal._validate_catalog(new, original)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_empty_journal_rejects_revision_mismatched_complete_inventory(monkeypatch, direction):
    old, new = render_routines(legacy=True), render_routines()
    authored = {name: [old[name], sql] if name in old else [sql] for name, sql in new.items()}
    bind = MagicMock()
    bind.execute.return_value.mappings.return_value.one_or_none.return_value = None

    def driver(sql):
        result = MagicMock()
        result.scalar_one.return_value = (
            0 if "COUNT(*)" in sql else ("20261009_09" if direction == "upgrade" else "20261013_10")
        )
        return result

    bind.exec_driver_sql.side_effect = driver
    journal = MySqlRoutineJournal(bind, authored)
    wrong_source = new if direction == "upgrade" else old
    monkeypatch.setattr(
        journal,
        "_validate_catalog",
        lambda *args: {name: digest(body(sql)) for name, sql in wrong_source.items()},
    )
    monkeypatch.setattr(journal, "_grants", lambda: [])
    with pytest.raises(RuntimeError, match="revision-matched"):
        journal.snapshot(new if direction == "upgrade" else old, direction)
    assert not any(
        str(call.args[0]).startswith(("INSERT", "DELETE")) for call in bind.execute.call_args_list
    )


@pytest.mark.parametrize(
    "mutation", ["exact", "mixed", "missing", "corrupt", "wrong-revision", "extra-row"]
)
def test_empty_journal_requires_complete_revision_matched_authored_catalog(monkeypatch, mutation):
    old, new = render_routines(legacy=True), render_routines()
    authored = {name: [old[name], sql] if name in old else [sql] for name, sql in new.items()}
    catalog = {
        name: (
            body(sql),
            "cardbi_p0_definer@%",
            "DEFINER",
            "READS SQL DATA"
            if "SQL SECURITY DEFINER READS SQL DATA" in sql
            else "MODIFIES SQL DATA",
        )
        for name, sql in old.items()
    }
    changed = next(name for name in old if body(old[name]) != body(new[name]))
    if mutation == "mixed":
        catalog[changed] = (body(new[changed]), *catalog[changed][1:])
    elif mutation == "missing":
        catalog.pop("lock_p0_authorization_scope")
    elif mutation == "corrupt":
        catalog[changed] = ("BEGIN SELECT 'unreviewed'; END", *catalog[changed][1:])
    bind = MagicMock()
    bind.execute.return_value.mappings.return_value.one_or_none.return_value = None

    def driver(sql):
        result = MagicMock()
        result.scalar_one.return_value = (
            int(mutation == "extra-row")
            if "COUNT(*)" in sql
            else ("20261013_10" if mutation == "wrong-revision" else "20261009_09")
            if "version_num" in sql
            else "cardbi_migration@%"
        )
        return result

    bind.exec_driver_sql.side_effect = driver
    journal = MySqlRoutineJournal(bind, authored)
    monkeypatch.setattr(journal, "_catalog", lambda: catalog)
    monkeypatch.setattr(journal, "_grants", lambda: [])
    if mutation == "exact":
        assert journal.snapshot(new, "upgrade") == []
    else:
        with pytest.raises(RuntimeError):
            journal.snapshot(new, "upgrade")
        assert not any(
            str(call.args[0]).startswith(("INSERT", "DELETE"))
            for call in bind.execute.call_args_list
        )


@pytest.mark.parametrize("boundary", ["drop", "create", "grant"])
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_restart_restores_original_recipients_and_grant_options(boundary, direction):
    from migrations.sql.p0_routine_install import install_routines

    durable = {
        "snapshot": None,
        "grants": [
            ("demo", "operator", "%", "Execute,Grant"),
            ("demo", "auditor", "%", "Execute"),
            ("demo", "maintainer", "%", "Alter Routine,Grant"),
        ],
    }
    original = list(durable["grants"])

    class Journal:
        def __init__(self, fail):
            self.fail = fail

        def snapshot(self, targets, direction):
            if durable["snapshot"] is None:
                durable["snapshot"] = list(durable["grants"])
            return durable["snapshot"]

        def ddl(self, sql):
            assert durable["snapshot"] == original
            if sql.startswith("DROP"):
                if sql.endswith(" demo"):
                    durable["grants"] = []
                phase = "drop"
            elif sql.startswith("CREATE"):
                phase = "create"
            else:
                phase = "grant"
                durable["grants"].append(sql)
            if phase == self.fail:
                self.fail = None
                raise RuntimeError("synthetic process interruption")

        def complete(self):
            durable["complete"] = True

    with pytest.raises(RuntimeError, match="interruption"):
        install_routines(Journal(boundary), {"demo": "CREATE PROCEDURE demo() SELECT 1"}, direction)
    install_routines(Journal(None), {"demo": "CREATE PROCEDURE demo() SELECT 1"}, direction)
    assert durable["complete"]
    assert len(durable["grants"]) == 3
    assert (
        "GRANT EXECUTE ON PROCEDURE demo TO 'operator'@'%' WITH GRANT OPTION" in durable["grants"]
    )
    assert "GRANT EXECUTE ON PROCEDURE demo TO 'auditor'@'%'" in durable["grants"]
    assert (
        "GRANT ALTER ROUTINE ON PROCEDURE demo TO 'maintainer'@'%' WITH GRANT OPTION"
        in durable["grants"]
    )
