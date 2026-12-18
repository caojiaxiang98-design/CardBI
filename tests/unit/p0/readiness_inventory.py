"""Render authored SQL strings in isolation; never execute a migration or SQL."""

import ast
import hashlib
from pathlib import Path
import re


def authored_routine_bodies(*, revision: str = "20261013_10") -> dict[str, str]:
    if revision == "20261013_10":
        from migrations.sql.p0_revision10 import render_routines

        return {
            name: re.split(
                r"SQL SECURITY DEFINER\s+(?:READS SQL DATA|MODIFIES SQL DATA)\s+", sql, maxsplit=1
            )[1]
            .replace("\r\n", "\n")
            .strip()
            for name, sql in render_routines().items()
        }
    return _revision08_bodies()


def _revision08_bodies() -> dict[str, str]:
    source = Path(__file__).resolve().parents[3] / (
        "migrations/versions/20261008_08_p0_campaign_evidence.py"
    )
    tree = ast.parse(source.read_text(encoding="utf-8"))
    bodies: dict[str, str] = {}
    digests: dict[str, str] = {}

    def collect(sql: str) -> None:
        match = re.search(
            r"PROCEDURE (\w+)\([\s\S]*?\)\s+SQL SECURITY DEFINER "
            r"(?:READS SQL DATA|MODIFIES SQL DATA)\s+([\s\S]+)",
            sql,
        )
        if match:
            body = re.sub(r"_utf8mb4(?='[\x20-\x7e]*?')", "", match[2])
            body = body.replace("\r\n", "\n").strip()
            bodies[match[1]] = body
            digests[match[1]] = hashlib.sha256(body.encode("utf-8")).hexdigest()

    names = {
        "_source_effect_resolution_procedure",
        "_create_authorization_procedures",
        "_create_runtime_procedures",
        "_create_registration_procedure",
        "_create_procedures",
        "_create_readiness_definition_projection",
        "_create_readiness_projection",
    }
    # Only SQL-string constructors are compiled. No imports, Alembic op,
    # upgrade/downgrade lifecycle, connection, or filesystem mutation is available.
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    namespace = {"_execute": collect, "_AUTHORED_BODY_DIGESTS": digests}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "_STRUCTURAL_SCHEMA_CTE",
                    "_STRUCTURAL_SCHEMA_SHA256",
                }:
                    namespace[target.id] = ast.literal_eval(node.value)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), namespace)
    collect(namespace["_source_effect_resolution_procedure"](stable_definer=True))
    namespace["_create_procedures"]()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "PROCEDURE assert_p0_downgrade_safe(" in node.value:
                collect(node.value)
    namespace["_create_readiness_definition_projection"]()
    namespace["_create_readiness_projection"]()
    return bodies
