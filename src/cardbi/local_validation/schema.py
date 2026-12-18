"""Independent local MySQL metadata; never imported into formal migrations.

Core scope, filters, identities, states and lineage are relational columns. Only
the frozen presentation model/dependency document uses JSON. No schema defaults.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    JSON,
    MetaData,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import BIGINT, DATETIME, DECIMAL, VARCHAR
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from cardbi.local_validation.contracts import LocalAttemptState, LocalJobState, LocalStage


class UTCDateTime(TypeDecorator[datetime]):
    """MySQL DATETIME(6) stores UTC; naive/non-UTC application input is rejected."""

    impl = DATETIME(fsp=6)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
            raise ValueError("UTC timestamp required")
        return value.replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


local_metadata = MetaData(
    naming_convention={
        "pk": "pk_%(table_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "ix": "ix_%(table_name)s_%(column_0_name)s",
    }
)
_OPTIONS: dict[str, Any] = dict(
    mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_0900_bin"
)

# Alembic's own version table must not inherit an unrelated database default.
# It deliberately does not enter the fifteen-table application metadata.
local_version_table = Table(
    "local_alembic_version",
    MetaData(),
    Column("version_num", VARCHAR(32, collation="utf8mb4_0900_bin"), primary_key=True),
    **_OPTIONS,
)


def _s(
    name: str, size: int = 128, *, null: bool = False, pk: bool = False, ref: str | None = None
) -> Column[Any]:
    args = (ForeignKey(ref),) if ref else ()
    return Column(
        name, VARCHAR(size, collation="utf8mb4_0900_bin"), *args, nullable=null, primary_key=pk
    )


def _n(name: str, *, null: bool = False) -> Column[Any]:
    return Column(name, BIGINT(unsigned=True), nullable=null)


def _t(name: str, *, null: bool = False) -> Column[Any]:
    return Column(name, UTCDateTime(), nullable=null)


def _b(name: str, *, null: bool = False) -> Column[Any]:
    return Column(name, Boolean(create_constraint=True, name=name + "_bool"), nullable=null)


def _table(name: str, *columns: Any) -> Table:
    return Table(name, local_metadata, *columns, **_OPTIONS)


def _enum(column: str, values: Any, name: str) -> CheckConstraint:
    return CheckConstraint(
        column + " IN (" + ",".join(repr(v.value) for v in values) + ")", name=name
    )


def _reuse() -> list[Column[Any]]:
    return [
        _s("mode", 32),
        _s("source", 64),
        _s("institution_id"),
        Column("business_date", Date, nullable=False),
        _s("binding_generation"),
        _s("artifact_sha256", 64),
        _s("capability_sha256", 64),
        _s("parser_version"),
        _s("dedup_version"),
    ]


def _cleanup(prefix: str = "cleanup_") -> list[Column[Any]]:
    return [
        _t(prefix + "checked_at_utc", null=True),
        _n(prefix + "active_process_count", null=True),
        _b(prefix + "containment_verified", null=True),
        _b(prefix + "remote_effect_unknown", null=True),
        _s(prefix + "evidence_sha256", 64, null=True),
    ]


local_plan = _table(
    "local_plan",
    _s("plan_id", pk=True),
    _s("actor_ref"),
    _s("request_sha256", 64),
    _s("plan_sha256", 64),
    _s("coverage_generation"),
    _s("binding_generation"),
    _s("artifact_sha256", 64),
    _s("capability_sha256", 64),
    _s("coverage_state_sha256", 64),
    _s("policy_version", 64),
    _n("timeout_seconds"),
    Column("window_start", Date, nullable=False),
    Column("window_end", Date, nullable=False),
    Column("comparison_start", Date, nullable=True),
    Column("comparison_end", Date, nullable=True),
    _t("created_at_utc"),
    _t("expires_at_utc"),
    _t("confirmed_at_utc", null=True),
    CheckConstraint("timeout_seconds BETWEEN 60 AND 3600", name="local_plan_timeout"),
)

local_job = _table(
    "local_job",
    _s("job_id", pk=True),
    _s("plan_id", ref="local_plan.plan_id"),
    _s("actor_ref"),
    _s("idempotency_key_sha256", 64),
    _s("state", 32),
    _s("stage", 32),
    _b("cancel_requested"),
    _s("owner_token", null=True),
    _s("worker_id", null=True),
    _n("fencing_token"),
    _t("lease_expires_at_utc", null=True),
    _t("created_at_utc"),
    _s("safe_error", 64, null=True),
    _s("snapshot_id", null=True),
    _s("publication_receipt_id", null=True),
    UniqueConstraint("plan_id"),
    UniqueConstraint("actor_ref", "idempotency_key_sha256"),
    _enum("state", LocalJobState, "local_job_state"),
    _enum("stage", LocalStage, "local_job_stage"),
)
Index("ix_local_job_queue", local_job.c.state, local_job.c.created_at_utc, local_job.c.job_id)

local_job_filter = _table(
    "local_job_filter",
    _s("plan_id", pk=True, ref="local_plan.plan_id"),
    _s("job_id", null=True, ref="local_job.job_id"),
    _s("dimension", 32, pk=True),
    _s("institution_id", pk=True),
    _s("value", 255, pk=True),
)

local_source_unit = _table(
    "local_source_unit",
    _s("source_unit_id", 64, pk=True),
    _s("mode", 32),
    _s("source", 64),
    _s("institution_id"),
    Column("business_date", Date, nullable=False),
    _s("active_attempt_id", null=True),
    _n("generation"),
    UniqueConstraint("mode", "source", "institution_id", "business_date"),
    CheckConstraint("mode='local_nonformal' AND source='card_order2.v1'", name="local_source_mode"),
    CheckConstraint("institution_id IN ('100570000001','101590000109')", name="local_source_scope"),
)

local_source_attempt = _table(
    "local_source_attempt",
    _s("attempt_id", pk=True),
    _s("source_unit_id", 64, ref="local_source_unit.source_unit_id"),
    _s("job_id", ref="local_job.job_id"),
    _n("ordinal"),
    _n("active_slot", null=True),
    *_reuse(),
    _s("state", 32),
    _n("timeout_seconds"),
    _s("confirmed_by"),
    _t("confirmed_at_utc"),
    _s("prior_attempt_id", null=True, ref="local_source_attempt.attempt_id"),
    _s("retry_ticket_id", null=True),
    _s("retry_plan_id", null=True, ref="local_plan.plan_id"),
    _s("retry_actor_ref", null=True),
    _s("retry_reason", 64, null=True),
    _b("remote_risk_accepted", null=True),
    _t("retry_expires_at_utc", null=True),
    *_cleanup("retry_cleanup_"),
    _t("reserved_at_utc", null=True),
    *_cleanup(),
    _s("process_identity_sha256", 64, null=True),
    _s("safe_error", 64, null=True),
    _n("raw_count", null=True),
    _n("accepted_count", null=True),
    _n("duplicate_count", null=True),
    UniqueConstraint("source_unit_id", "ordinal", name="uq_local_attempt_ordinal"),
    UniqueConstraint("source_unit_id", "active_slot", name="uq_local_attempt_active"),
    UniqueConstraint("source_unit_id", "attempt_id", name="uq_local_attempt_source_identity"),
    UniqueConstraint("retry_ticket_id"),
    CheckConstraint("active_slot IS NULL OR active_slot=1", name="local_attempt_slot"),
    CheckConstraint(
        "ordinal>=1 AND timeout_seconds BETWEEN 60 AND 3600", name="local_attempt_bounds"
    ),
    _enum("state", LocalAttemptState, "local_attempt_state"),
)

local_source_unit.append_constraint(
    ForeignKeyConstraint(
        ["source_unit_id", "active_attempt_id"],
        ["local_source_attempt.source_unit_id", "local_source_attempt.attempt_id"],
        name="fk_local_source_unit_active_attempt",
        use_alter=True,
    )
)

local_input_version = _table(
    "local_input_version",
    _s("input_version_id", pk=True),
    _s("receipt_id"),
    _s("attempt_id", ref="local_source_attempt.attempt_id"),
    *_reuse(),
    _s("raw_sha256", 64),
    _s("accepted_content_sha256", 64),
    _s("member_sha256", 64),
    _n("raw_count"),
    _n("accepted_count"),
    _n("duplicate_count"),
    _n("conflict_count"),
    _n("quarantined_count"),
    _b("complete"),
    _t("committed_at_utc"),
    UniqueConstraint("receipt_id"),
    UniqueConstraint("attempt_id"),
    CheckConstraint(
        "conflict_count=0 AND quarantined_count=0 AND complete=1", name="local_input_quality"
    ),
    CheckConstraint("raw_count=accepted_count+duplicate_count", name="local_input_counts"),
)

local_job_unit = _table(
    "local_job_unit",
    _s("unit_id", pk=True),
    _s("plan_id", ref="local_plan.plan_id"),
    _s("job_id", null=True, ref="local_job.job_id"),
    _n("sequence"),
    *_reuse(),
    _s("input_version_id", null=True, ref="local_input_version.input_version_id"),
    _s("attempt_id", null=True, ref="local_source_attempt.attempt_id"),
    _s("prior_attempt_id", null=True, ref="local_source_attempt.attempt_id"),
    _s("retry_ticket_id", null=True),
    _s("confirmed_retry_ticket_id", null=True),
    _s("retry_actor_ref", null=True),
    _s("retry_reason", 64, null=True),
    _b("remote_risk_accepted", null=True),
    _t("retry_expires_at_utc", null=True),
    *_cleanup("retry_cleanup_"),
    UniqueConstraint("plan_id", "sequence", name="uq_local_job_unit_sequence"),
    UniqueConstraint("confirmed_retry_ticket_id", name="uq_local_job_unit_confirmed_retry"),
    UniqueConstraint(
        "plan_id", "source", "institution_id", "business_date", name="uq_local_job_unit_source"
    ),
    CheckConstraint(
        "input_version_id IS NULL OR attempt_id IS NULL",
        name="local_unit_input_or_attempt",
    ),
)

local_launch_event = _table(
    "local_launch_event",
    _s("event_id", pk=True),
    _s("attempt_id", ref="local_source_attempt.attempt_id"),
    _s("kind", 32),
    _t("occurred_at_utc"),
    _s("evidence_sha256", 64),
    _s("process_identity_sha256", 64, null=True),
    *_cleanup(),
    UniqueConstraint("attempt_id", "kind"),
    CheckConstraint(
        "kind IN ('reserved','contained','resumed','cleanup')", name="local_launch_kind"
    ),
)

local_ods_row_version = _table(
    "local_ods_row_version",
    _s("row_version_id", 64, pk=True),
    _s("candidate_key_digest", 64),
    _s("canonical_digest", 64),
    _n("row_number"),
    _s("attempt_id", ref="local_source_attempt.attempt_id"),
    _s("raw_sha256", 64),
    _s("source_resource_id", 64),
    _s("institution_id"),
    _s("system_trace_no", null=True),
    _s("first_observed_run_id", 64),
    _n("batch_id"),
    _t("observed_at_utc"),
    Column("business_date", Date, nullable=False),
    _s("transaction_time_source_text", 64),
    _t("transaction_time_utc"),
    _s("transaction_time_precision", 32),
    _s("source_timezone", 64),
    *[
        _s(name, 255)
        for name in (
            "institution_name",
            "payment_channel_name",
            "payment_type_name",
            "owning_channel_name",
            "merchant_name",
            "payment_response_description",
            "risk_response_description",
        )
    ],
    *[
        _s(name)
        for name in (
            "payment_channel_id",
            "owning_channel_id",
            "merchant_id",
            "card_type",
            "payment_type_id",
            "three_ds_tag",
            "transaction_type",
            "status",
            "payment_response_code",
            "risk_response_code",
            "bin6",
            "masked_card_group",
            "amount_band",
        )
    ],
    _s("currency", 3),
    _s("amount_text"),
    Column("amount", DECIMAL(65, 2), nullable=False),
    _s("three_ds_fee_text"),
    Column("three_ds_fee", DECIMAL(65, 2), nullable=False),
    _s("three_ds_fee_tag"),
    _t("committed_at_utc"),
    UniqueConstraint("candidate_key_digest", "canonical_digest"),
)

local_input_member = _table(
    "local_input_member",
    _s("input_version_id", pk=True, ref="local_input_version.input_version_id"),
    _s("row_version_id", 64, pk=True, ref="local_ods_row_version.row_version_id"),
    _n("sequence"),
    UniqueConstraint("input_version_id", "sequence"),
)

local_report_snapshot = _table(
    "local_report_snapshot",
    _s("snapshot_id", pk=True),
    _s("job_id", ref="local_job.job_id"),
    _s("report_id"),
    _s("mode", 32),
    _s("contract_version", 64),
    _s("request_sha256", 64),
    _s("content_sha256", 64),
    _s("state", 32),
    Column("model_json", JSON, nullable=False),
    _t("created_at_utc"),
    _t("frozen_at_utc", null=True),
    _s("publication_receipt_id", null=True),
    _t("published_at_utc", null=True),
    CheckConstraint(
        "mode='local_nonformal' AND contract_version='cardbi.local-report-input.v1'",
        name="local_snapshot_mode",
    ),
    UniqueConstraint("publication_receipt_id"),
)
local_snapshot_input = _table(
    "local_snapshot_input",
    _s("snapshot_id", pk=True, ref="local_report_snapshot.snapshot_id"),
    _s("input_version_id", pk=True, ref="local_input_version.input_version_id"),
    _s("member_sha256", 64),
    _s("dependencies_sha256", 64),
    Column("dependencies_json", JSON, nullable=False),
)
local_report_pointer = _table(
    "local_report_pointer",
    _s("report_id", pk=True),
    _s("snapshot_id", ref="local_report_snapshot.snapshot_id"),
    _n("revision"),
    _s("publication_receipt_id"),
    _t("published_at_utc"),
    UniqueConstraint("publication_receipt_id"),
)
local_artifact = _table(
    "local_artifact",
    _s("artifact_id", pk=True),
    _s("kind", 32),
    _s("owner_ref"),
    _s("snapshot_id", null=True, ref="local_report_snapshot.snapshot_id"),
    _s("attempt_id", null=True, ref="local_source_attempt.attempt_id"),
    _s("object_key", 255),
    _s("content_sha256", 64),
    _n("size_bytes"),
    _t("created_at_utc"),
    _t("expires_at_utc"),
    UniqueConstraint("object_key"),
)
local_event = _table(
    "local_event",
    _s("event_id", pk=True),
    _s("actor_ref"),
    _s("action", 64),
    _s("object_ref"),
    _s("safe_code", 64, null=True),
    _s("correlation_id"),
    _t("occurred_at_utc"),
)

# Freeze l01's authored inventory BEFORE additive tables/indexes. This is a
# separate graph: adding an FK/index below cannot mutate historical l01 DDL.
local_l01_metadata = MetaData(naming_convention=local_metadata.naming_convention)
for _baseline_table in tuple(local_metadata.tables.values()):
    _frozen_table = _baseline_table.to_metadata(local_l01_metadata)
    # SQLAlchemy's copy iterates a constraint set. Restore authored ordering
    # as well as semantics so historical CREATE text remains byte-identical.
    _original_constraints = {str(c.name): c for c in _baseline_table.constraints}
    for _frozen_constraint in _frozen_table.constraints:
        _frozen_constraint._creation_order = _original_constraints[
            str(_frozen_constraint.name)
        ]._creation_order

local_control_request = _table(
    "local_control_request",
    _s("request_id", pk=True, ref="local_event.event_id"),
    _s("kind", 32),
    _s("actor_ref"),
    _s("idempotency_key_sha256", 64),
    _s("payload_sha256", 64),
    Column("window_start", Date, nullable=True),
    Column("window_end", Date, nullable=True),
    Column("comparison_start", Date, nullable=True),
    Column("comparison_end", Date, nullable=True),
    _s("prior_attempt_id", null=True, ref="local_source_attempt.attempt_id"),
    _s("retry_reason", 64, null=True),
    _b("remote_risk_accepted", null=True),
    _t("created_at_utc"),
    _t("expires_at_utc"),
    _s("result_plan_id", null=True, ref="local_plan.plan_id"),
    _b("result_complete", null=True),
    _s("coverage_generation", null=True),
    _s("binding_generation", null=True),
    _s("artifact_sha256", 64, null=True),
    _s("capability_sha256", 64, null=True),
    _s("policy_sha256", 64, null=True),
    _t("checked_at_utc", null=True),
    UniqueConstraint("actor_ref", "kind", "idempotency_key_sha256"),
    CheckConstraint("kind IN ('preview','dimensions','retry_preview')", name="control_kind"),
    CheckConstraint(
        "(kind IN ('preview','dimensions') AND window_start IS NOT NULL "
        "AND window_end IS NOT NULL AND prior_attempt_id IS NULL "
        "AND retry_reason IS NULL AND remote_risk_accepted IS NULL) OR "
        "(kind='retry_preview' AND window_start IS NULL AND window_end IS NULL "
        "AND comparison_start IS NULL AND comparison_end IS NULL "
        "AND prior_attempt_id IS NOT NULL AND retry_reason IS NOT NULL "
        "AND remote_risk_accepted IS NOT NULL)",
        name="control_input_matrix",
    ),
    CheckConstraint("window_start IS NULL OR window_start<=window_end", name="control_window"),
    CheckConstraint(
        "(comparison_start IS NULL AND comparison_end IS NULL) OR "
        "(comparison_start IS NOT NULL AND comparison_end IS NOT NULL "
        "AND comparison_start<=comparison_end "
        "AND (TO_DAYS(window_end)-TO_DAYS(window_start))="
        "(TO_DAYS(comparison_end)-TO_DAYS(comparison_start)) "
        "AND (comparison_end<window_start OR comparison_start>window_end))",
        name="control_comparison",
    ),
    CheckConstraint(
        "retry_reason IS NULL OR retry_reason IN "
        "('ACCOUNT_CONFIRMED','TIMEOUT_POLICY_CHANGED','OPERATOR_REVIEWED')",
        name="control_retry_reason",
    ),
    CheckConstraint(
        "(result_plan_id IS NULL AND result_complete IS NULL AND coverage_generation IS NULL "
        "AND binding_generation IS NULL AND artifact_sha256 IS NULL "
        "AND capability_sha256 IS NULL AND policy_sha256 IS NULL AND checked_at_utc IS NULL) OR "
        "(result_plan_id IS NOT NULL AND result_complete IS NOT NULL "
        "AND coverage_generation IS NOT NULL AND binding_generation IS NOT NULL "
        "AND artifact_sha256 IS NOT NULL AND capability_sha256 IS NOT NULL "
        "AND policy_sha256 IS NOT NULL AND checked_at_utc IS NOT NULL)",
        name="control_result_matrix",
    ),
    CheckConstraint(
        "expires_at_utc>created_at_utc AND expires_at_utc<=(created_at_utc+INTERVAL 600 SECOND)",
        name="control_expiry",
    ),
    CheckConstraint(
        "checked_at_utc IS NULL OR checked_at_utc>=created_at_utc", name="control_checked_time"
    ),
    *[
        CheckConstraint(f"REGEXP_LIKE({name},'^[0-9a-f]{{64}}$','c')", name="control_" + name)
        for name in (
            "idempotency_key_sha256",
            "payload_sha256",
            "artifact_sha256",
            "capability_sha256",
            "policy_sha256",
        )
    ],
)

local_control_value = _table(
    "local_control_value",
    _s("request_id", pk=True, ref="local_control_request.request_id"),
    _s("row_kind", 32, pk=True),
    _s("dimension", 32, pk=True),
    _s("institution_id", pk=True),
    _s("value", 255, pk=True),
    CheckConstraint(
        "row_kind IN ('SCOPE_INSTITUTION','FILTER','MERCHANT','OPTION')", name="control_row_kind"
    ),
    CheckConstraint(
        "(row_kind='SCOPE_INSTITUTION' AND dimension='INSTITUTION' "
        "AND institution_id<>'' AND value='') OR "
        "(row_kind IN ('MERCHANT','OPTION') AND dimension='merchant' "
        "AND institution_id<>'' AND value<>'') OR "
        "(row_kind IN ('FILTER','OPTION') AND dimension IN "
        "('payment_channel_id','owning_channel_id','currency','card_type',"
        "'payment_type_id','three_ds_tag') AND institution_id='' AND value<>'')",
        name="control_value_matrix",
    ),
    CheckConstraint(
        "institution_id='' OR institution_id IN ('100570000001','101590000109')",
        name="control_value_scope",
    ),
)

Index(
    "ix_local_event_action_time_event",
    local_event.c.action,
    local_event.c.occurred_at_utc,
    local_event.c.event_id,
)
Index(
    "ix_local_event_correlation_time_event",
    local_event.c.correlation_id,
    local_event.c.occurred_at_utc,
    local_event.c.event_id,
)

# A durable row-lock identity serializes this single-source data domain, even
# when the queue is empty (locking an empty query is isolation-dependent).
QUEUE_GATE_ID = "local-queue-gate-v1"
