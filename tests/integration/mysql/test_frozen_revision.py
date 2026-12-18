"""Independent MySQL checks for the frozen Round 1B Alembic revision."""

from collections.abc import Callable
import pytest
from sqlalchemy import Connection

from cardbi.ingestion.card_order2.models import RowIssue, RowIssueCode
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_COLUMN_INDEX, CARD_ORDER2_COLUMNS
from cardbi.persistence.schema import metadata


pytestmark = pytest.mark.integration


EXPECTED_TABLES = {
    "ingestion_batch",
    "ingestion_attempt",
    "ods_card_order_version",
    "ods_card_order_conflict_version",
    "ods_card_order_current",
    "ingestion_row_finding",
    "input_version",
    "input_version_member",
    "ingestion_checkpoint",
}

_ANALYTICS_COLUMNS = (
    ("transaction_time_source_text", "varchar(64)", False),
    ("transaction_time_utc", "datetime(6)", False),
    ("transaction_time_precision", "varchar(16)", False),
    ("institution_id", "varchar(128)", False),
    ("institution_name", "varchar(255)", False),
    ("payment_channel_id", "varchar(128)", False),
    ("payment_channel_name", "varchar(255)", False),
    ("payment_type_id", "varchar(128)", False),
    ("payment_type_name", "varchar(255)", False),
    ("owning_channel_id", "varchar(128)", False),
    ("owning_channel_name", "varchar(255)", False),
    ("merchant_id", "varchar(255)", False),
    ("merchant_name", "varchar(255)", False),
    ("transaction_type", "varchar(128)", False),
    ("card_type", "varchar(128)", False),
    ("currency", "varchar(3)", False),
    ("amount_text", "varchar(128)", False),
    ("amount", "decimal(65,2)", False),
    ("status", "varchar(32)", False),
    ("bin6", "varchar(6)", False),
    ("masked_card_group", "varchar(128)", False),
    ("amount_band", "varchar(128)", False),
    ("three_ds_fee_text", "varchar(128)", False),
    ("three_ds_fee", "decimal(65,2)", False),
    ("three_ds_fee_tag", "varchar(128)", False),
    ("payment_response_code", "varchar(128)", False),
    ("payment_response_description", "varchar(255)", False),
    ("risk_response_code", "varchar(128)", False),
    ("risk_response_description", "varchar(255)", False),
)

EXPECTED_COLUMNS = {
    "ingestion_batch": (
        ("batch_id", "bigint unsigned", False),
        ("source_resource_id", "varchar(255)", False),
        ("institution_id", "varchar(128)", False),
        ("business_date", "date", False),
        ("status", "varchar(32)", False),
        ("created_at_utc", "datetime(6)", False),
        ("updated_at_utc", "datetime(6)", False),
    ),
    "ingestion_attempt": (
        ("attempt_id", "bigint unsigned", False),
        ("batch_id", "bigint unsigned", False),
        ("run_id", "varchar(64)", False),
        ("attempt_number", "bigint unsigned", False),
        ("stage", "varchar(32)", False),
        ("status", "varchar(32)", False),
        ("started_at_utc", "datetime(6)", False),
        ("finished_at_utc", "datetime(6)", True),
        ("raw_sha256", "binary(32)", False),
        ("raw_size_bytes", "bigint unsigned", False),
        ("schema_version", "varchar(64)", False),
        ("parser_version", "varchar(64)", False),
        ("dedup_version", "varchar(64)", False),
        ("raw_count", "bigint unsigned", False),
        ("parsed_count", "bigint unsigned", False),
        ("accepted_count", "bigint unsigned", False),
        ("duplicate_count", "bigint unsigned", False),
        ("conflict_count", "bigint unsigned", False),
        ("quarantined_count", "bigint unsigned", False),
        ("safe_error_code", "varchar(64)", True),
        ("committed_input_version_id", "binary(32)", True),
    ),
    "ods_card_order_version": (
        ("row_version_id", "binary(32)", False),
        ("candidate_key_digest", "binary(32)", False),
        ("canonical_digest", "binary(32)", False),
        ("source_resource_id", "varchar(255)", False),
        ("first_observed_batch_id", "bigint unsigned", False),
        ("first_observed_run_id", "varchar(64)", False),
        ("raw_sha256", "binary(32)", False),
        ("observed_at_utc", "datetime(6)", False),
        ("committed_at_utc", "datetime(6)", False),
        *_ANALYTICS_COLUMNS,
    ),
    "ods_card_order_conflict_version": (
        ("conflict_version_id", "binary(32)", False),
        ("attempt_id", "bigint unsigned", False),
        ("first_observed_batch_id", "bigint unsigned", False),
        ("first_observed_run_id", "varchar(64)", False),
        ("candidate_key_digest", "binary(32)", False),
        ("canonical_digest", "binary(32)", False),
        ("source_resource_id", "varchar(255)", False),
        ("raw_sha256", "binary(32)", False),
        ("observed_at_utc", "datetime(6)", False),
        ("committed_at_utc", "datetime(6)", False),
        *_ANALYTICS_COLUMNS,
    ),
    "ods_card_order_current": (
        ("candidate_key_digest", "binary(32)", False),
        ("row_version_id", "binary(32)", False),
        ("created_at_utc", "datetime(6)", False),
        ("updated_at_utc", "datetime(6)", False),
    ),
    "ingestion_row_finding": (
        ("finding_id", "bigint unsigned", False),
        ("attempt_id", "bigint unsigned", False),
        ("row_number", "bigint unsigned", False),
        ("classification", "varchar(16)", False),
        ("issue_code", "varchar(64)", True),
        ("candidate_key_digest", "binary(32)", True),
        ("canonical_digest", "binary(32)", True),
        ("created_at_utc", "datetime(6)", False),
    ),
    "input_version": (
        ("input_version_id", "binary(32)", False),
        ("batch_id", "bigint unsigned", False),
        ("run_id", "varchar(64)", False),
        ("attempt_number", "bigint unsigned", False),
        ("raw_sha256", "binary(32)", False),
        ("schema_version", "varchar(64)", False),
        ("parser_version", "varchar(64)", False),
        ("dedup_version", "varchar(64)", False),
        ("accepted_content_sha256", "binary(32)", False),
        ("raw_count", "bigint unsigned", False),
        ("parsed_count", "bigint unsigned", False),
        ("accepted_count", "bigint unsigned", False),
        ("duplicate_count", "bigint unsigned", False),
        ("conflict_count", "bigint unsigned", False),
        ("quarantined_count", "bigint unsigned", False),
        ("committed_at_utc", "datetime(6)", False),
    ),
    "input_version_member": (
        ("input_version_id", "binary(32)", False),
        ("row_version_id", "binary(32)", False),
        ("created_at_utc", "datetime(6)", False),
    ),
    "ingestion_checkpoint": (
        ("checkpoint_id", "bigint unsigned", False),
        ("source_resource_id", "varchar(255)", False),
        ("institution_id", "varchar(128)", False),
        ("confirmed_business_date", "date", False),
        ("revision", "bigint unsigned", False),
        ("updated_at_utc", "datetime(6)", False),
    ),
}

EXPECTED_PRIMARY_KEYS = {
    "ingestion_batch": ("batch_id",),
    "ingestion_attempt": ("attempt_id",),
    "ods_card_order_version": ("row_version_id",),
    "ods_card_order_conflict_version": ("conflict_version_id",),
    "ods_card_order_current": ("candidate_key_digest",),
    "ingestion_row_finding": ("finding_id",),
    "input_version": ("input_version_id",),
    "input_version_member": ("input_version_id", "row_version_id"),
    "ingestion_checkpoint": ("checkpoint_id",),
}

EXPECTED_UNIQUES = {
    "ingestion_batch": {
        "uq_ingestion_batch_identity": ("source_resource_id", "institution_id", "business_date")
    },
    "ingestion_attempt": {
        "uq_ingestion_attempt_identity": ("batch_id", "run_id", "attempt_number")
    },
    "ods_card_order_version": {
        "uq_ods_card_order_version_identity": ("candidate_key_digest", "canonical_digest"),
        "uq_ods_card_order_version_current_target": ("candidate_key_digest", "row_version_id"),
    },
    "ods_card_order_conflict_version": {
        "uq_ods_card_order_conflict_identity": (
            "attempt_id",
            "candidate_key_digest",
            "canonical_digest",
        )
    },
    "ods_card_order_current": {},
    "ingestion_row_finding": {"uq_ingestion_row_finding_identity": ("attempt_id", "row_number")},
    "input_version": {
        "uq_input_version_attempt_identity": (
            "batch_id",
            "run_id",
            "attempt_number",
            "input_version_id",
        )
    },
    "input_version_member": {},
    "ingestion_checkpoint": {
        "uq_ingestion_checkpoint_identity": ("source_resource_id", "institution_id")
    },
}

EXPECTED_CHECKS = {
    "ingestion_batch": {
        "ck_ingestion_batch_status": "28607374617475736020696E20285F757466386D62345C2772756E6E696E675C272C5F757466386D62345C2772656A65637465645C272C5F757466386D62345C27636F6D6D69747465645C272C5F757466386D62345C276661696C65645C272929"
    },
    "ingestion_attempt": {
        "ck_ingestion_attempt_status": "28607374617475736020696E20285F757466386D62345C2772756E6E696E675C272C5F757466386D62345C2772656A65637465645C272C5F757466386D62345C27636F6D6D69747465645C272C5F757466386D62345C276661696C65645C272929"
    },
    "ods_card_order_version": {
        "ck_ods_card_order_version_status": "28607374617475736020696E20285F757466386D62345C27C3A6C288C290C3A5C28AC29F5C272C5F757466386D62345C27C3A5C2A4C2B1C3A8C2B4C2A55C272929"
    },
    "ods_card_order_conflict_version": {
        "ck_ods_card_order_conflict_version_status": "28607374617475736020696E20285F757466386D62345C27C3A6C288C290C3A5C28AC29F5C272C5F757466386D62345C27C3A5C2A4C2B1C3A8C2B4C2A55C272929"
    },
    "ods_card_order_current": {},
    "ingestion_row_finding": {
        "ck_ingestion_row_finding_classification": "2860636C617373696669636174696F6E6020696E20285F757466386D62345C276475706C69636174655C272C5F757466386D62345C27636F6E666C6963745C272C5F757466386D62345C2771756172616E74696E65645C272929"
    },
    "input_version": {},
    "input_version_member": {},
    "ingestion_checkpoint": {},
}

EXPECTED_FOREIGN_KEYS = {
    "ingestion_attempt": {
        "fk_ingestion_attempt_batch_id_ingestion_batch": (
            ("batch_id",),
            "ingestion_batch",
            ("batch_id",),
        ),
        "ingestion_attempt_committed_input_identity": (
            ("batch_id", "run_id", "attempt_number", "committed_input_version_id"),
            "input_version",
            ("batch_id", "run_id", "attempt_number", "input_version_id"),
        ),
    },
    "ods_card_order_version": {
        "fk_ods_card_order_version_first_observed_batch_id_ingest_2157": (
            ("first_observed_batch_id",),
            "ingestion_batch",
            ("batch_id",),
        )
    },
    "ods_card_order_conflict_version": {
        "fk_ods_card_order_conflict_version_attempt_id_ingestion_attempt": (
            ("attempt_id",),
            "ingestion_attempt",
            ("attempt_id",),
        ),
        "fk_ods_card_order_conflict_version_first_observed_batch__9569": (
            ("first_observed_batch_id",),
            "ingestion_batch",
            ("batch_id",),
        ),
    },
    "ods_card_order_current": {
        "ods_card_order_current_version": (
            ("candidate_key_digest", "row_version_id"),
            "ods_card_order_version",
            ("candidate_key_digest", "row_version_id"),
        )
    },
    "ingestion_row_finding": {
        "fk_ingestion_row_finding_attempt_id_ingestion_attempt": (
            ("attempt_id",),
            "ingestion_attempt",
            ("attempt_id",),
        )
    },
    "input_version": {
        "fk_input_version_batch_id_ingestion_batch": (
            ("batch_id",),
            "ingestion_batch",
            ("batch_id",),
        ),
        "input_version_attempt_identity": (
            ("batch_id", "run_id", "attempt_number"),
            "ingestion_attempt",
            ("batch_id", "run_id", "attempt_number"),
        ),
    },
    "input_version_member": {
        "fk_input_version_member_input_version_id_input_version": (
            ("input_version_id",),
            "input_version",
            ("input_version_id",),
        ),
        "fk_input_version_member_row_version_id_ods_card_order_version": (
            ("row_version_id",),
            "ods_card_order_version",
            ("row_version_id",),
        ),
    },
    "ingestion_batch": {},
    "ingestion_checkpoint": {},
}

EXPECTED_INDEXES = {
    "ingestion_batch": {
        "uq_ingestion_batch_identity": (
            False,
            ("source_resource_id", "institution_id", "business_date"),
        )
    },
    "ingestion_attempt": {
        "uq_ingestion_attempt_identity": (False, ("batch_id", "run_id", "attempt_number")),
        "ingestion_attempt_committed_input_identity": (
            True,
            ("batch_id", "run_id", "attempt_number", "committed_input_version_id"),
        ),
    },
    "ods_card_order_version": {
        "uq_ods_card_order_version_identity": (False, ("candidate_key_digest", "canonical_digest")),
        "uq_ods_card_order_version_current_target": (
            False,
            ("candidate_key_digest", "row_version_id"),
        ),
        "fk_ods_card_order_version_first_observed_batch_id_ingest_2157": (
            True,
            ("first_observed_batch_id",),
        ),
    },
    "ods_card_order_conflict_version": {
        "uq_ods_card_order_conflict_identity": (
            False,
            ("attempt_id", "candidate_key_digest", "canonical_digest"),
        ),
        "fk_ods_card_order_conflict_version_first_observed_batch__9569": (
            True,
            ("first_observed_batch_id",),
        ),
    },
    "ods_card_order_current": {
        "ods_card_order_current_version": (True, ("candidate_key_digest", "row_version_id"))
    },
    "ingestion_row_finding": {
        "uq_ingestion_row_finding_identity": (False, ("attempt_id", "row_number"))
    },
    "input_version": {
        "uq_input_version_attempt_identity": (
            False,
            ("batch_id", "run_id", "attempt_number", "input_version_id"),
        )
    },
    "input_version_member": {
        "fk_input_version_member_row_version_id_ods_card_order_version": (True, ("row_version_id",))
    },
    "ingestion_checkpoint": {
        "uq_ingestion_checkpoint_identity": (False, ("source_resource_id", "institution_id"))
    },
}


def test_initial_revision_does_not_call_mutable_application_metadata(
    monkeypatch: pytest.MonkeyPatch,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    """A later metadata edit cannot change the historical 20260922_01 migration."""

    def fail_if_called(*_: object, **__: object) -> None:
        raise AssertionError("historical revision called mutable application metadata")

    with monkeypatch.context() as patch:
        patch.setattr(metadata, "create_all", fail_if_called)
        patch.setattr(metadata, "drop_all", fail_if_called)
        alembic_upgrade_test("head")
        alembic_downgrade_test("base")


def test_migrated_schema_matches_the_frozen_round_1b_contract(
    mysql_admin_connection: Connection,
    alembic_upgrade_test: Callable[[str], None],
    alembic_downgrade_test: Callable[[str], None],
) -> None:
    """A revision edit cannot drift any Round 1B table, column, key, check, index, or FK."""
    alembic_upgrade_test("20260922_01")
    columns = _columns(mysql_admin_connection)

    assert set(columns) == EXPECTED_TABLES
    assert columns == EXPECTED_COLUMNS
    assert _primary_keys(mysql_admin_connection) == EXPECTED_PRIMARY_KEYS
    assert _unique_keys(mysql_admin_connection) == EXPECTED_UNIQUES
    assert _check_constraints(mysql_admin_connection) == EXPECTED_CHECKS
    assert _indexes(mysql_admin_connection) == EXPECTED_INDEXES
    assert _foreign_keys(mysql_admin_connection) == EXPECTED_FOREIGN_KEYS
    alembic_downgrade_test("base")


def test_excess_scale_is_quarantined_before_any_row_reaches_mysql(
    mysql_admin_connection: Connection, migrated_schema: None
) -> None:
    """Parser rejection cannot be bypassed into MySQL's scale-rounding DECIMAL coercion."""
    parsed = parse_card_order2_row(1, _card_order2_row("1.234"))

    assert parsed == RowIssue(1, RowIssueCode.INVALID_MONEY)
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT COUNT(*) FROM ods_card_order_version"
        ).scalar_one()
        == 0
    )
    assert (
        mysql_admin_connection.exec_driver_sql(
            "SELECT COUNT(*) FROM ods_card_order_conflict_version"
        ).scalar_one()
        == 0
    )


def _columns(connection: Connection) -> dict[str, tuple[tuple[str, str, bool], ...]]:
    rows = connection.exec_driver_sql(
        "SELECT table_name, column_name, column_type, is_nullable "
        "FROM information_schema.columns WHERE table_schema = DATABASE() "
        "AND table_name <> 'alembic_version' ORDER BY table_name, ordinal_position"
    ).all()
    result: dict[str, list[tuple[str, str, bool]]] = {}
    for table_name, column_name, column_type, is_nullable in rows:
        result.setdefault(table_name, []).append((column_name, column_type, is_nullable == "YES"))
    return {table_name: tuple(values) for table_name, values in result.items()}


def _primary_keys(connection: Connection) -> dict[str, tuple[str, ...]]:
    rows = connection.exec_driver_sql(
        "SELECT table_name, column_name FROM information_schema.key_column_usage "
        "WHERE table_schema = DATABASE() AND table_name <> 'alembic_version' "
        "AND constraint_name = 'PRIMARY' "
        "ORDER BY table_name, ordinal_position"
    ).all()
    result: dict[str, list[str]] = {}
    for table_name, column_name in rows:
        result.setdefault(table_name, []).append(column_name)
    return {table_name: tuple(values) for table_name, values in result.items()}


def _unique_keys(connection: Connection) -> dict[str, dict[str, tuple[str, ...]]]:
    rows = connection.exec_driver_sql(
        "SELECT table_name, constraint_name, column_name FROM information_schema.key_column_usage "
        "WHERE constraint_schema = DATABASE() AND constraint_name <> 'PRIMARY' "
        "AND constraint_name IN (SELECT constraint_name FROM information_schema.table_constraints "
        "WHERE constraint_schema = DATABASE() AND constraint_type = 'UNIQUE') "
        "ORDER BY table_name, constraint_name, ordinal_position"
    ).all()
    result = {table_name: {} for table_name in EXPECTED_TABLES}
    for table_name, constraint_name, column_name in rows:
        values = result[table_name].setdefault(constraint_name, [])
        values.append(column_name)
    return {
        table_name: {name: tuple(values) for name, values in keys.items()}
        for table_name, keys in result.items()
    }


def _check_constraints(connection: Connection) -> dict[str, dict[str, str]]:
    rows = connection.exec_driver_sql(
        "SELECT tc.table_name, tc.constraint_name, HEX(cc.check_clause) "
        "FROM information_schema.table_constraints AS tc "
        "JOIN information_schema.check_constraints AS cc "
        "ON cc.constraint_schema = tc.constraint_schema AND cc.constraint_name = tc.constraint_name "
        "WHERE tc.constraint_schema = DATABASE() AND tc.constraint_type = 'CHECK' "
        "ORDER BY tc.table_name, tc.constraint_name"
    ).all()
    result = {table_name: {} for table_name in EXPECTED_TABLES}
    for table_name, constraint_name, check_clause in rows:
        result[table_name][constraint_name] = check_clause
    return result


def _indexes(connection: Connection) -> dict[str, dict[str, tuple[bool, tuple[str, ...]]]]:
    rows = connection.exec_driver_sql(
        "SELECT table_name, index_name, non_unique, column_name FROM information_schema.statistics "
        "WHERE table_schema = DATABASE() AND index_name <> 'PRIMARY' "
        "ORDER BY table_name, index_name, seq_in_index"
    ).all()
    result = {table_name: {} for table_name in EXPECTED_TABLES}
    for table_name, index_name, non_unique, column_name in rows:
        is_non_unique, values = result[table_name].setdefault(index_name, (bool(non_unique), []))
        values.append(column_name)
        result[table_name][index_name] = (is_non_unique, values)
    return {
        table_name: {
            name: (non_unique, tuple(values)) for name, (non_unique, values) in indexes.items()
        }
        for table_name, indexes in result.items()
    }


def _foreign_keys(
    connection: Connection,
) -> dict[str, dict[str, tuple[tuple[str, ...], str, tuple[str, ...]]]]:
    rows = connection.exec_driver_sql(
        "SELECT table_name, constraint_name, column_name, referenced_table_name, referenced_column_name "
        "FROM information_schema.key_column_usage WHERE constraint_schema = DATABASE() "
        "AND referenced_table_name IS NOT NULL ORDER BY table_name, constraint_name, ordinal_position"
    ).all()
    result = {table_name: {} for table_name in EXPECTED_TABLES}
    for table_name, constraint_name, column_name, target_table, target_column in rows:
        local_columns, _, target_columns = result[table_name].setdefault(
            constraint_name, ([], target_table, [])
        )
        local_columns.append(column_name)
        target_columns.append(target_column)
    return {
        table_name: {
            name: (tuple(local), target, tuple(remote))
            for name, (local, target, remote) in keys.items()
        }
        for table_name, keys in result.items()
    }


def _card_order2_row(amount: str) -> tuple[str, ...]:
    values = ["synthetic" for _ in CARD_ORDER2_COLUMNS]
    values[CARD_ORDER2_COLUMN_INDEX["交易时间"]] = "2026/8/1 0:46"
    values[CARD_ORDER2_COLUMN_INDEX["系统流水号"]] = "trace-001"
    values[CARD_ORDER2_COLUMN_INDEX["机构编号"]] = "institution"
    values[CARD_ORDER2_COLUMN_INDEX["商户币种"]] = "PHP"
    values[CARD_ORDER2_COLUMN_INDEX["交易金额"]] = amount
    values[CARD_ORDER2_COLUMN_INDEX["交易状态"]] = "成功"
    values[CARD_ORDER2_COLUMN_INDEX["3DS费用"]] = "0"
    return tuple(values)
