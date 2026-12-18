"""Structural prerequisite for the endpoint proof, qualified BEFORE publication.

No schema/engine creation or mutation. Runtime excludes schema maintenance during
the hold, member/ODS UPDATE/DELETE, and code that bypasses FK checks. This is not
security against arbitrary SQL-credential/session compromise.
"""

from sqlalchemy import Connection, inspect
from sqlalchemy.dialects.mysql import BIGINT

from cardbi.contracts.report_input import SafeCode, _reject


def qualify_membership_shape(connection: Connection) -> None:
    if connection.dialect.name != "mysql":
        _reject(SafeCode.INVALID_CONTRACT)
    catalog = inspect(connection)
    table = "local_input_member"
    sequence = next(
        (column for column in catalog.get_columns(table) if column["name"] == "sequence"), None
    )
    if (
        sequence is None
        or sequence["nullable"]
        or not isinstance(sequence["type"], BIGINT)
        or not sequence["type"].unsigned
        or catalog.get_pk_constraint(table)["constrained_columns"]
        != ["input_version_id", "row_version_id"]
        or not any(
            constraint["column_names"] == ["input_version_id", "sequence"]
            for constraint in catalog.get_unique_constraints(table)
        )
    ):
        _reject(SafeCode.MEMBER_MISMATCH)
    schema = connection.dialect.default_schema_name
    foreign = catalog.get_foreign_keys(table)
    expected = {
        (("input_version_id",), schema, "local_input_version", ("input_version_id",)),
        (("row_version_id",), schema, "local_ods_row_version", ("row_version_id",)),
    }
    found = set()
    for constraint in foreign:
        options = constraint.get("options", {})
        if any(
            str(options.get(action) or "RESTRICT").upper() not in ("RESTRICT", "NO ACTION")
            for action in ("ondelete", "onupdate")
        ):
            _reject(SafeCode.MEMBER_MISMATCH)
        found.add(
            (
                tuple(constraint["constrained_columns"]),
                constraint.get("referred_schema") or schema,
                constraint["referred_table"],
                tuple(constraint["referred_columns"]),
            )
        )
    if (
        len(foreign) != 2
        or found != expected
        or any(
            str(catalog.get_table_options(name).get("mysql_engine", "")).upper() != "INNODB"
            for name in (table, "local_input_version", "local_ods_row_version")
        )
    ):
        _reject(SafeCode.MEMBER_MISMATCH)
