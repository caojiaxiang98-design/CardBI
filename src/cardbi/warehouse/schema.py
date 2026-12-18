"""Typed MySQL storage contract for qualified immutable report snapshots."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    ForeignKeyConstraint,
    Index,
    PrimaryKeyConstraint,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import BIGINT, BINARY, DATETIME, DECIMAL, JSON, TINYINT, VARCHAR

from cardbi.persistence.schema import metadata

_COLLATION = "utf8mb4_0900_bin"
_OPTIONS: dict[str, Any] = {
    "mysql_engine": "InnoDB",
    "mysql_charset": "utf8mb4",
    "mysql_collate": _COLLATION,
}


def _text(name: str, size: int = 255, *, nullable: bool = False) -> Column[str]:
    return Column(name, VARCHAR(size, collation=_COLLATION), nullable=nullable)


def _digest(name: str, *, nullable: bool = False) -> Column[bytes]:
    return Column(name, BINARY(32), nullable=nullable)


def _time(name: str, *, nullable: bool = False) -> Column[datetime]:
    return Column(name, DATETIME(fsp=6), nullable=nullable)


def _count(name: str, *, nullable: bool = False) -> Column[int]:
    return Column(name, BIGINT(unsigned=True), nullable=nullable)


def _dimensions() -> tuple[Column[Any], ...]:
    return (
        Column("business_date", Date, nullable=False),
        _count("source_hour"),
        _text("institution_id", 128),
        _text("payment_channel_id", 128),
        _text("owning_channel_id", 128),
        _text("merchant_id"),
        _text("currency", 3),
        _text("transaction_type", 128),
        _text("card_type", 128),
        _text("bin6", 16),
        _text("three_ds_tag", 128),
        _text("payment_type_id", 128),
        _text("response_code", 128),
    )


report_input_qualification = Table(
    "report_input_qualification",
    metadata,
    _text("qualification_id", 64),
    _text("campaign_id", 128),
    _digest("campaign_manifest_sha256"),
    _digest("task7_ready_sha256"),
    _digest("task9_handoff_sha256"),
    _text("source_time_state", 32),
    _text("confirmed_source_timezone", 128, nullable=True),
    _time("created_at_utc"),
    PrimaryKeyConstraint("qualification_id", name="report_input_qualification"),
    UniqueConstraint(
        "campaign_id", "task9_handoff_sha256", name="report_input_qualification_handoff"
    ),
    CheckConstraint(
        "source_time_state IN ('timezone_unconfirmed','confirmed')",
        name="report_input_qualification_source_time",
    ),
    **_OPTIONS,
)

report_qualification_input = Table(
    "report_qualification_input",
    metadata,
    _text("qualification_id", 64),
    _text("source_resource_id"),
    _text("institution_id", 128),
    Column("business_date", Date, nullable=False),
    _digest("input_version_id"),
    _text("run_id", 64),
    _digest("raw_sha256"),
    _digest("accepted_content_sha256"),
    PrimaryKeyConstraint(
        "qualification_id",
        "source_resource_id",
        "institution_id",
        "business_date",
        name="report_qualification_input",
    ),
    ForeignKeyConstraint(
        ["qualification_id"],
        ["report_input_qualification.qualification_id"],
        name="report_qualification_input_receipt",
        ondelete="RESTRICT",
    ),
    ForeignKeyConstraint(
        ["input_version_id"],
        ["input_version.input_version_id"],
        name="report_qualification_input_version",
        ondelete="RESTRICT",
    ),
    **_OPTIONS,
)

report_manifest = Table(
    "report_manifest",
    metadata,
    _digest("manifest_sha256"),
    _text("contract_version", 64),
    _text("build_mode", 16),
    _time("cutoff_utc"),
    _text("source_time_state", 32),
    _text("confirmed_source_timezone", 128, nullable=True),
    _text("qualification_id", 64, nullable=True),
    _time("created_at_utc"),
    PrimaryKeyConstraint("manifest_sha256", name="report_manifest"),
    ForeignKeyConstraint(
        ["qualification_id"],
        ["report_input_qualification.qualification_id"],
        name="report_manifest_qualification",
        ondelete="RESTRICT",
    ),
    CheckConstraint("build_mode IN ('synthetic','qualified')", name="report_manifest_mode"),
    CheckConstraint(
        "source_time_state IN ('timezone_unconfirmed','confirmed')",
        name="report_manifest_source_time",
    ),
    **_OPTIONS,
)

report_manifest_input = Table(
    "report_manifest_input",
    metadata,
    _digest("manifest_sha256"),
    _text("source_resource_id"),
    _text("institution_id", 128),
    Column("business_date", Date, nullable=False),
    _digest("input_version_id"),
    _text("run_id", 64),
    _digest("raw_sha256"),
    _digest("accepted_content_sha256"),
    PrimaryKeyConstraint(
        "manifest_sha256",
        "source_resource_id",
        "institution_id",
        "business_date",
        name="report_manifest_input",
    ),
    ForeignKeyConstraint(
        ["manifest_sha256"],
        ["report_manifest.manifest_sha256"],
        name="report_manifest_input_manifest",
        ondelete="RESTRICT",
    ),
    ForeignKeyConstraint(
        ["input_version_id"],
        ["input_version.input_version_id"],
        name="report_manifest_input_version",
        ondelete="RESTRICT",
    ),
    UniqueConstraint(
        "manifest_sha256", "input_version_id", name="report_manifest_input_selected_version"
    ),
    Index("ix_report_manifest_input_version", "manifest_sha256", "input_version_id"),
    **_OPTIONS,
)

report_manifest_dependency = Table(
    "report_manifest_dependency",
    metadata,
    _digest("manifest_sha256"),
    _text("dependency_kind", 128),
    _text("dependency_version", 64),
    _digest("dependency_sha256"),
    PrimaryKeyConstraint("manifest_sha256", "dependency_kind", name="report_manifest_dependency"),
    ForeignKeyConstraint(
        ["manifest_sha256"],
        ["report_manifest.manifest_sha256"],
        name="report_manifest_dependency_manifest",
        ondelete="RESTRICT",
    ),
    **_OPTIONS,
)

report_build = Table(
    "report_build",
    metadata,
    _digest("snapshot_id"),
    _text("report_id", 64),
    _digest("manifest_sha256"),
    _digest("request_sha256"),
    _count("build_sequence"),
    _text("build_state", 16),
    _digest("owner_token"),
    _text("safe_failure_code", 64, nullable=True),
    Column("model_json", JSON, nullable=True),
    _time("created_at_utc"),
    _time("updated_at_utc"),
    PrimaryKeyConstraint("snapshot_id", name="report_build"),
    ForeignKeyConstraint(
        ["manifest_sha256"],
        ["report_manifest.manifest_sha256"],
        name="report_build_manifest",
        ondelete="RESTRICT",
    ),
    UniqueConstraint("report_id", "build_sequence", name="report_build_sequence"),
    CheckConstraint(
        "build_state IN ('pending','building','validated','frozen','failed')",
        name="report_build_state",
    ),
    CheckConstraint("build_sequence>0", name="report_build_positive_sequence"),
    **_OPTIONS,
)

report_build_stage = Table(
    "report_build_stage",
    metadata,
    _digest("snapshot_id"),
    _text("stage", 16),
    _digest("stage_sha256"),
    _text("stage_state", 16),
    _count("record_count"),
    _time("completed_at_utc"),
    PrimaryKeyConstraint("snapshot_id", "stage", name="report_build_stage"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_build.snapshot_id"],
        name="report_build_stage_build",
        ondelete="RESTRICT",
    ),
    CheckConstraint("stage IN ('dwd','dws','ads','validation')", name="report_build_stage_name"),
    CheckConstraint("stage_state='complete'", name="report_build_stage_complete"),
    **_OPTIONS,
)

dwd_card_order_fact = Table(
    "dwd_card_order_fact",
    metadata,
    _digest("snapshot_id"),
    _digest("fact_id"),
    _digest("row_version_id"),
    _digest("candidate_key_digest"),
    *_dimensions(),
    _text("transaction_kind", 32),
    _time("confirmed_event_utc", nullable=True),
    Column("amount", DECIMAL(65, 2), nullable=False),
    _text("transaction_status", 32),
    PrimaryKeyConstraint("snapshot_id", "fact_id", name="dwd_card_order_fact"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_build.snapshot_id"],
        name="dwd_card_order_fact_build",
        ondelete="RESTRICT",
    ),
    UniqueConstraint("snapshot_id", "row_version_id", name="dwd_fact_row_version"),
    UniqueConstraint("snapshot_id", "candidate_key_digest", name="dwd_fact_candidate"),
    CheckConstraint(
        "transaction_kind IN ('consumption','return','refund','preauthorization','unknown')",
        name="dwd_fact_kind",
    ),
    CheckConstraint("transaction_status IN ('成功','失败')", name="dwd_fact_status"),
    CheckConstraint("source_hour<=23", name="dwd_fact_hour"),
    Index("ix_dwd_snapshot_business_institution", "snapshot_id", "business_date", "institution_id"),
    **_OPTIONS,
)

dwd_fact_lineage = Table(
    "dwd_fact_lineage",
    metadata,
    _digest("snapshot_id"),
    _digest("fact_id"),
    _digest("manifest_sha256"),
    _digest("input_version_id"),
    _digest("row_version_id"),
    _count("batch_id"),
    _text("run_id", 64),
    _digest("raw_sha256"),
    _time("observed_at_utc"),
    _time("committed_at_utc"),
    PrimaryKeyConstraint(
        "snapshot_id", "fact_id", "input_version_id", "row_version_id", name="dwd_fact_lineage"
    ),
    ForeignKeyConstraint(
        ["snapshot_id", "fact_id"],
        ["dwd_card_order_fact.snapshot_id", "dwd_card_order_fact.fact_id"],
        name="dwd_fact_lineage_fact",
        ondelete="RESTRICT",
    ),
    ForeignKeyConstraint(
        ["input_version_id", "row_version_id"],
        ["input_version_member.input_version_id", "input_version_member.row_version_id"],
        name="dwd_fact_lineage_member",
        ondelete="RESTRICT",
    ),
    ForeignKeyConstraint(
        ["manifest_sha256", "input_version_id"],
        ["report_manifest_input.manifest_sha256", "report_manifest_input.input_version_id"],
        name="dwd_fact_lineage_selected_input",
        ondelete="RESTRICT",
    ),
    **_OPTIONS,
)

dws_transaction_cell = Table(
    "dws_transaction_cell",
    metadata,
    _digest("snapshot_id"),
    _digest("cell_sha256"),
    *_dimensions(),
    _count("success_count"),
    _count("failed_count"),
    Column("attempt_amount", DECIMAL(65, 2), nullable=False),
    Column("success_amount", DECIMAL(65, 2), nullable=False),
    PrimaryKeyConstraint("snapshot_id", "cell_sha256", name="dws_transaction_cell"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_build.snapshot_id"],
        name="dws_transaction_cell_build",
        ondelete="RESTRICT",
    ),
    CheckConstraint("source_hour<=23", name="dws_transaction_cell_hour"),
    Index("ix_dws_snapshot_business_institution", "snapshot_id", "business_date", "institution_id"),
    Index("ix_dws_snapshot_currency", "snapshot_id", "currency"),
    **_OPTIONS,
)

dws_card_group_cell = Table(
    "dws_card_group_cell",
    metadata,
    _digest("snapshot_id"),
    _digest("group_cell_sha256"),
    _text("masked_card_group", 128),
    _digest("transaction_cell_sha256"),
    _count("success_count"),
    _count("failed_count"),
    Column("attempt_amount", DECIMAL(65, 2), nullable=False),
    Column("success_amount", DECIMAL(65, 2), nullable=False),
    PrimaryKeyConstraint("snapshot_id", "group_cell_sha256", name="dws_card_group_cell"),
    ForeignKeyConstraint(
        ["snapshot_id", "transaction_cell_sha256"],
        ["dws_transaction_cell.snapshot_id", "dws_transaction_cell.cell_sha256"],
        name="dws_card_group_transaction_cell",
        ondelete="RESTRICT",
    ),
    **_OPTIONS,
)

ads_report_metric = Table(
    "ads_report_metric",
    metadata,
    _digest("snapshot_id"),
    _text("module_id", 128),
    _count("row_ordinal"),
    Column("window_start", Date, nullable=False),
    Column("window_end", Date, nullable=False),
    _text("group_by_key", 255),
    Column("business_date", Date, nullable=True),
    Column("source_hour", TINYINT(unsigned=True), nullable=True),
    _text("institution_id", 128, nullable=True),
    _text("payment_channel_id", 128, nullable=True),
    _text("owning_channel_id", 128, nullable=True),
    _text("merchant_id", nullable=True),
    _text("dimension_currency", 3, nullable=True),
    _text("transaction_type", 128, nullable=True),
    _text("card_type", 128, nullable=True),
    _text("bin6", 16, nullable=True),
    _text("three_ds_tag", 128, nullable=True),
    _text("payment_type_id", 128, nullable=True),
    _text("response_code", 128, nullable=True),
    _text("metric_id", 128),
    _text("metric_version", 64),
    _text("currency", 3),
    _text("metric_state", 16),
    _count("count_value", nullable=True),
    Column("ratio_value", DECIMAL(65, 18), nullable=True),
    Column("money_value", DECIMAL(65, 2), nullable=True),
    _count("numerator_count", nullable=True),
    _count("denominator_count", nullable=True),
    Column("reason_codes", JSON, nullable=False),
    PrimaryKeyConstraint(
        "snapshot_id", "module_id", "row_ordinal", "metric_id", "currency", name="ads_report_metric"
    ),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_build.snapshot_id"],
        name="ads_report_metric_build",
        ondelete="RESTRICT",
    ),
    CheckConstraint(
        "metric_state IN ('available','degraded','unavailable')", name="ads_report_metric_state"
    ),
    CheckConstraint("window_start<=window_end", name="ads_report_metric_window"),
    CheckConstraint("source_hour IS NULL OR source_hour<=23", name="ads_report_metric_hour"),
    Index("ix_ads_report_metric_snapshot_metric", "snapshot_id", "metric_id"),
    **_OPTIONS,
)

ads_report_module = Table(
    "ads_report_module",
    metadata,
    _digest("snapshot_id"),
    _count("chapter_id"),
    _text("chapter_title"),
    _text("module_id", 128),
    _count("module_ordinal"),
    _text("capability_state", 16),
    Column("reason_codes", JSON, nullable=False),
    Column("required_fields", JSON, nullable=False),
    Column("metric_references", JSON, nullable=False),
    _digest("rows_sha256"),
    PrimaryKeyConstraint("snapshot_id", "module_id", name="ads_report_module"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_build.snapshot_id"],
        name="ads_report_module_build",
        ondelete="RESTRICT",
    ),
    CheckConstraint("chapter_id BETWEEN 1 AND 8", name="ads_report_module_chapter"),
    CheckConstraint(
        "capability_state IN ('available','degraded','unavailable')", name="ads_report_module_state"
    ),
    **_OPTIONS,
)

ads_report_conclusion = Table(
    "ads_report_conclusion",
    metadata,
    _digest("snapshot_id"),
    _text("conclusion_id", 128),
    _text("conclusion_kind", 16),
    Column("window_start", Date, nullable=False),
    Column("window_end", Date, nullable=False),
    Column("metric_references", JSON, nullable=False),
    Column("limitations", JSON, nullable=False),
    PrimaryKeyConstraint("snapshot_id", "conclusion_id", name="ads_report_conclusion"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_build.snapshot_id"],
        name="ads_report_conclusion_build",
        ondelete="RESTRICT",
    ),
    CheckConstraint(
        "conclusion_kind IN ('fact','needs_review')", name="ads_report_conclusion_kind"
    ),
    CheckConstraint("window_start<=window_end", name="ads_report_conclusion_window"),
    **_OPTIONS,
)

report_snapshot = Table(
    "report_snapshot",
    metadata,
    _digest("snapshot_id"),
    _text("report_id", 64),
    _digest("manifest_sha256"),
    _digest("request_sha256"),
    _count("build_sequence"),
    _digest("dwd_sha256"),
    _digest("dws_sha256"),
    _digest("ads_sha256"),
    _digest("validation_sha256"),
    _digest("content_sha256"),
    Column("model_json", JSON, nullable=False),
    _time("frozen_at_utc"),
    PrimaryKeyConstraint("snapshot_id", name="report_snapshot"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_build.snapshot_id"],
        name="report_snapshot_build",
        ondelete="RESTRICT",
    ),
    ForeignKeyConstraint(
        ["manifest_sha256"],
        ["report_manifest.manifest_sha256"],
        name="report_snapshot_manifest",
        ondelete="RESTRICT",
    ),
    UniqueConstraint("report_id", "build_sequence", name="report_snapshot_sequence"),
    **_OPTIONS,
)

report_publication_pointer = Table(
    "report_publication_pointer",
    metadata,
    _text("report_id", 64),
    _digest("snapshot_id", nullable=True),
    _count("revision"),
    _time("updated_at_utc"),
    PrimaryKeyConstraint("report_id", name="report_publication_pointer"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_snapshot.snapshot_id"],
        name="report_publication_pointer_snapshot",
        ondelete="RESTRICT",
    ),
    CheckConstraint(
        "(revision=0 AND snapshot_id IS NULL) OR (revision>0 AND snapshot_id IS NOT NULL)",
        name="report_publication_pointer_state",
    ),
    **_OPTIONS,
)

report_publication_audit = Table(
    "report_publication_audit",
    metadata,
    Column("publication_id", BIGINT(unsigned=True), primary_key=True, autoincrement=True),
    _text("report_id", 64),
    _digest("snapshot_id"),
    _count("revision"),
    _digest("audit_sha256"),
    _time("published_at_utc"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["report_snapshot.snapshot_id"],
        name="report_publication_audit_snapshot",
        ondelete="RESTRICT",
    ),
    UniqueConstraint("report_id", "snapshot_id", name="report_publication_audit_snapshot_once"),
    UniqueConstraint("report_id", "revision", name="report_publication_audit_revision"),
    Index("ix_report_publication_audit_report_sequence", "report_id", "revision"),
    **_OPTIONS,
)

REPORT_TABLES: tuple[Table, ...] = (
    report_input_qualification,
    report_qualification_input,
    report_manifest,
    report_manifest_input,
    report_manifest_dependency,
    report_build,
    report_build_stage,
    dwd_card_order_fact,
    dwd_fact_lineage,
    dws_transaction_cell,
    dws_card_group_cell,
    ads_report_metric,
    ads_report_module,
    ads_report_conclusion,
    report_snapshot,
    report_publication_pointer,
    report_publication_audit,
)

__all__ = [table.name for table in REPORT_TABLES] + ["REPORT_TABLES"]
