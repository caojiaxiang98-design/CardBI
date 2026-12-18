"""Typed control requests/options and bounded event lookup indexes only."""

import importlib.util
from pathlib import Path
import re

from alembic import op
from sqlalchemy import CheckConstraint, Connection, Index, Table, inspect, select, text

from cardbi.local_validation.schema import (
    QUEUE_GATE_ID,
    local_control_request,
    local_control_value,
    local_event,
)

revision = "20261020_l02"
down_revision = "20261019_l01"
branch_labels = None
depends_on = None

# Reuse l01's authored MySQL reflection checks without copying its validator.
# Resolve the sibling file, independent of the process cwd/package installation.
_spec = importlib.util.spec_from_file_location(
    "_cardbi_local_l01_checks",
    Path(__file__).with_name("20261019_l01_local_validation.py"),
)
assert _spec is not None and _spec.loader is not None
_baseline = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_baseline)

_TABLES = (local_control_request, local_control_value)
_INDEX_NAMES = ("ix_local_event_action_time_event", "ix_local_event_correlation_time_event")
_INDEXES = tuple(next(i for i in local_event.indexes if i.name == name) for name in _INDEX_NAMES)


def _check_shape(sql: str) -> tuple[object, ...]:
    """Closed l02 CHECK grammar; retain Boolean AND/OR and scalar precedence.

    This is deliberately not a SQL parser for arbitrary commands. Only the
    predicates/functions already authored by these two tables are accepted.
    Parentheses can disappear only through parsing an equivalent expression.
    """
    pattern = r"'(?:''|\\.|[^'\\])*'|`[^`]+`|[a-zA-Z_][a-zA-Z_0-9]*|[0-9]+|<=|>=|<>|!=|[(),=<>+\-]"
    tokens: list[str] = []
    position = 0
    for match in re.finditer(pattern, sql):
        if sql[position : match.start()].strip():
            raise RuntimeError("Local control restart found incompatible CHECK syntax")
        token = match.group()
        position = match.end()
        if token.casefold() == "_utf8mb4":
            continue
        tokens.append(token if token.startswith("'") else token.strip("`").casefold())
    if sql[position:].strip() or not tokens:
        raise RuntimeError("Local control restart found incompatible CHECK syntax")

    def top_level(items: list[str]) -> list[int]:
        depth = 0
        positions = []
        for i, item in enumerate(items):
            if item == "(":
                depth += 1
            elif item == ")":
                depth -= 1
            elif depth == 0:
                positions.append(i)
            if depth < 0 or depth > 64:
                raise RuntimeError("Local control restart found incompatible CHECK grouping")
        if depth:
            raise RuntimeError("Local control restart found incompatible CHECK grouping")
        return positions

    def shape(items: list[str]) -> tuple[object, ...]:
        while items and items[0] == "(" and not top_level(items):
            items = items[1:-1]
        positions = top_level(items)
        # Lowest precedence first. Splitting at the rightmost scalar operator
        # preserves subtraction/interval grouping rather than flattening it.
        for operators in (
            {"or"},
            {"and"},
            {"=", "<>", "!=", "<", "<=", ">", ">=", "is", "in"},
            {"+", "-"},
        ):
            cuts = [i for i in positions if items[i] in operators]
            if not cuts:
                continue
            cut = cuts[-1]
            operator = items[cut]
            left, right = items[:cut], items[cut + 1 :]
            if operator == "is":
                if right not in (["null"], ["not", "null"]):
                    raise RuntimeError("Local control restart found incompatible CHECK predicate")
                return ("is", shape(left), tuple(right))
            if operator == "in":
                return ("in", shape(left), arguments(right))
            children = (shape(left), shape(right))
            if operator in {"and", "or"}:
                # Associative regrouping alone is harmless; mixed AND/OR is not.
                flattened: list[object] = []
                for child in children:
                    flattened.extend(child[1:] if child[0] == operator else (child,))
                return (operator, *flattened)
            return ("<>" if operator == "!=" else operator, *children)
        if len(items) == 1:
            return ("value", items[0])
        if (
            len(items) == 3
            and items[0] == "interval"
            and items[1].isdigit()
            and items[2] == "second"
        ):
            return ("interval", items[1], "second")
        if items and items[0] in {"to_days", "regexp_like"}:
            return (items[0], arguments(items[1:]))
        raise RuntimeError("Local control restart found incompatible CHECK expression")

    def arguments(items: list[str]) -> tuple[object, ...]:
        if not items or items[0] != "(" or items[-1] != ")" or top_level(items):
            raise RuntimeError("Local control restart found incompatible CHECK arguments")
        items = items[1:-1]
        cuts = [-1, *(i for i in top_level(items) if items[i] == ","), len(items)]
        return tuple(shape(items[a + 1 : b]) for a, b in zip(cuts, cuts[1:]))

    return shape(tokens)


def _assert_table(connection: Connection, table: Table) -> None:
    _baseline._assert_existing_table(connection, table)
    catalog = inspect(connection)
    expected_shapes = {
        str(c.name): _check_shape(
            str(
                c.sqltext.compile(
                    dialect=connection.dialect,
                    compile_kwargs={"literal_binds": True, "include_table": False},
                )
            )
        )
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    actual_shapes = {
        str(c["name"]): _check_shape(c["sqltext"])
        for c in catalog.get_check_constraints(table.name)
    }
    if actual_shapes != expected_shapes:
        raise RuntimeError("Local control restart found incompatible CHECK grouping")
    # l01 normalizes operator case for SHOW CREATE. These binary control enums
    # additionally require literal case to remain exact (preview != PREVIEW).
    expected_literals = {
        str(c.name): re.findall(r"'(?:''|[^'])*'", str(c.sqltext))
        for c in table.constraints
        if isinstance(c, CheckConstraint)
    }
    actual_literals = {
        str(c["name"]): re.findall(r"'(?:''|[^'])*'", c["sqltext"])
        for c in catalog.get_check_constraints(table.name)
    }
    if actual_literals != expected_literals:
        raise RuntimeError("Local control restart found incompatible check literals")
    for column in catalog.get_columns(table.name):
        if column.get("default") is not None or column.get("computed") or column.get("identity"):
            raise RuntimeError("Local control restart found incompatible authored defaults")
    for fk in catalog.get_foreign_keys(table.name):
        options = fk.get("options", {})
        if any(
            options.get(key, "RESTRICT").upper() not in {"RESTRICT", "NO ACTION"}
            for key in ("ondelete", "onupdate")
        ):
            raise RuntimeError("Local control restart found incompatible foreign key actions")
    # A matching expression with NOT ENFORCED is not an authored constraint.
    enforced = {
        str(row[0]): str(row[1])
        for row in connection.execute(
            text(
                "SELECT CONSTRAINT_NAME, ENFORCED FROM information_schema.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:table_name "
                "AND CONSTRAINT_TYPE='CHECK'"
            ),
            {"table_name": table.name},
        ).all()
    }
    expected = {str(c.name) for c in table.constraints if isinstance(c, CheckConstraint)}
    if set(enforced) != expected or any(value != "YES" for value in enforced.values()):
        raise RuntimeError("Local control restart found incompatible check enforcement")
    # Only MySQL's required FK/unique support indexes may accompany the PK.
    supported = {
        tuple(fk.parent.name for fk in constraint.elements)
        for constraint in table.foreign_key_constraints
    }
    for index in catalog.get_indexes(table.name):
        if not index.get("unique") and tuple(index["column_names"]) not in supported:
            raise RuntimeError("Local control restart found incompatible extra indexes")
        if index.get("dialect_options", {}).get("mysql_length"):
            raise RuntimeError("Local control restart found incompatible prefix index")


def _index_present(connection: Connection, index: Index) -> bool:
    found = next(
        (
            item
            for item in inspect(connection).get_indexes("local_event")
            if item["name"] == index.name
        ),
        None,
    )
    if found is None:
        return False
    if (
        tuple(found["column_names"]) != tuple(index.columns.keys())
        or found.get("unique")
        or found.get("dialect_options", {}).get("mysql_length")
        or found.get("column_sorting")
    ):
        raise RuntimeError("Local control restart found incompatible event index")
    return True


def upgrade() -> None:
    connection = op.get_bind()
    existing = set(inspect(connection).get_table_names())
    # Validate ALL surviving l02 objects before ANY new DDL on a restart.
    for table in _TABLES:
        if table.name in existing:
            _assert_table(connection, table)
    present = {index.name: _index_present(connection, index) for index in _INDEXES}
    for table in _TABLES:
        if table.name not in existing:
            table.create(connection)
    for index in _INDEXES:
        if not present[index.name]:
            index.create(connection)
    for table in _TABLES:
        _assert_table(connection, table)
    for index in _INDEXES:
        if not _index_present(connection, index):
            raise RuntimeError("Local control migration missing authored event index")


def downgrade() -> None:
    connection = op.get_bind()
    existing = set(inspect(connection).get_table_names())
    # Guard the WHOLE domain before the first DROP even when the requested
    # target is l01: a later revision's empty tables do not mean empty evidence.
    # The sole original queue-gate seed is not business/control evidence.
    for table in (*_baseline.local_metadata.sorted_tables, *_TABLES):
        if table.name not in existing:
            if table in _TABLES:
                continue  # A prior empty l02 downgrade may have dropped it.
            raise RuntimeError("Local baseline schema missing; downgrade refused")
        query = select(table).limit(1)
        if table.name == "local_event":
            query = query.where(table.c.event_id != QUEUE_GATE_ID)
        if connection.execute(query).first() is not None:
            raise RuntimeError("Local evidence exists; downgrade refused")
    # Never delete evidence to make a downgrade possible. Validate every
    # surviving authored l02 object before issuing any destructive statement.
    for table in _TABLES:
        if table.name in existing:
            _assert_table(connection, table)
    # MySQL commits each DROP. Missing authored objects can be a previous
    # empty downgrade's interruption; verify all survivors before continuing.
    present = {index.name: _index_present(connection, index) for index in _INDEXES}
    for table in reversed(_TABLES):
        if table.name in existing:
            table.drop(connection)
    for index in reversed(_INDEXES):
        if present[index.name]:
            index.drop(connection)
