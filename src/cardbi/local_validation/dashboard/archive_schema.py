"""l05 archive metadata only; stored state never authorizes artifact bytes.

Trusted services must authenticate the held snapshot/query, normalized filters,
artifact receipt and durable audit commit. No renderer/source/runtime capability.
"""

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    ForeignKeyConstraint,
    Index,
    MetaData,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import BIGINT, VARCHAR
from sqlalchemy.sql.schema import SchemaItem

from cardbi.local_validation.contracts import LocalErrorCode
from cardbi.local_validation.schema import UTCDateTime
from .schema import local_dashboard_publication

archive_metadata = MetaData()


def _s(name: str, length: int = 128, *, pk: bool = False, null: bool = False) -> Column[str]:
    return Column(
        name, VARCHAR(length, collation="utf8mb4_0900_bin"), primary_key=pk, nullable=null
    )


def _n(name: str, *, null: bool = False) -> Column[int]:
    return Column(name, BIGINT(unsigned=True), nullable=null)


def _table(name: str, *items: SchemaItem) -> Table:
    return Table(
        "local_dashboard_" + name,
        archive_metadata,
        *items,
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
    )


_ERRORS = ",".join(repr(c.value) for c in LocalErrorCode)
local_dashboard_archive = _table(
    "archive",
    _s("archive_id", 64, pk=True),
    _s("actor_ref"),
    _s("idempotency_key_sha256", 64),
    _s("payload_sha256", 64),
    _s("query_sha256", 64),
    _s("dataset_sha256", 64),
    _s("snapshot_id", 64),
    _s("scope_sha256", 64),
    Column("window_start", Date, nullable=False),
    Column("window_end", Date, nullable=False),
    Column("comparison_start", Date),
    Column("comparison_end", Date),
    _n("institution_count"),
    _n("filter_count"),
    _s("state", 32),
    Column("created_at_utc", UTCDateTime(), nullable=False),
    Column("expires_at_utc", UTCDateTime(), nullable=False),
    _s("lease_owner", null=True),
    _n("lease_generation"),
    Column("lease_expires_at_utc", UTCDateTime()),
    _s("safe_error", 64, null=True),
    _s("renderer_version", 64),
    _s("css_version", 64),
    *(
        _s(n, 64, null=True)
        for n in ("template_sha256", "css_sha256", "chart_sha256", "view_sha256")
    ),
    _s("artifact_id", 128, null=True),
    _s("artifact_sha256", 64, null=True),
    _n("byte_count", null=True),
    _s("receipt_id", 128, null=True),
    _s("receipt_sha256", 64, null=True),
    UniqueConstraint("actor_ref", "idempotency_key_sha256", name="uq_arch_actor_key"),
    UniqueConstraint(
        "archive_id", "actor_ref", "snapshot_id", "query_sha256", name="uq_arch_audit_identity"
    ),
    UniqueConstraint("artifact_id", name="uq_arch_artifact"),
    UniqueConstraint("receipt_id", name="uq_arch_receipt"),
    ForeignKeyConstraint(
        ["snapshot_id"], [local_dashboard_publication.c.snapshot_id], name="fk_arch_publication"
    ),
    CheckConstraint("window_start<=window_end", name="ck_arch_scope_order"),
    CheckConstraint(
        "(comparison_start IS NULL AND comparison_end IS NULL AND TO_DAYS(window_end)-TO_DAYS(window_start)<31) OR "
        "(comparison_start IS NOT NULL AND comparison_end IS NOT NULL AND comparison_start<=comparison_end AND comparison_end<window_start AND "
        "TO_DAYS(window_end)-TO_DAYS(window_start)=TO_DAYS(comparison_end)-TO_DAYS(comparison_start) AND TO_DAYS(window_end)-TO_DAYS(window_start)<15)",
        name="ck_arch_comparison",
    ),
    CheckConstraint(
        "institution_count>=1 AND institution_count<=2 AND filter_count<=700",
        name="ck_arch_cardinality",
    ),
    CheckConstraint(
        "state IN ('queued','building','ready','failed','expired','unknown')", name="ck_arch_state"
    ),
    CheckConstraint("created_at_utc<expires_at_utc", name="ck_arch_times"),
    CheckConstraint(f"safe_error IN ({_ERRORS})", name="ck_arch_safe_error"),
    CheckConstraint(
        "(lease_owner IS NULL AND lease_expires_at_utc IS NULL) OR (lease_owner IS NOT NULL AND lease_expires_at_utc IS NOT NULL AND lease_generation>0 AND created_at_utc<lease_expires_at_utc AND lease_expires_at_utc<=expires_at_utc)",
        name="ck_arch_lease",
    ),
    CheckConstraint("state<>'building' OR lease_owner IS NOT NULL", name="ck_arch_build_lease"),
    CheckConstraint(
        "state IN ('queued','building') OR lease_owner IS NULL", name="ck_arch_terminal_lease"
    ),
    CheckConstraint(
        "(artifact_id IS NULL AND artifact_sha256 IS NULL AND byte_count IS NULL) OR (artifact_id IS NOT NULL AND artifact_sha256 IS NOT NULL AND byte_count IS NOT NULL AND byte_count>0 AND byte_count<=20971520)",
        name="ck_arch_artifact_pair",
    ),
    CheckConstraint(
        "(receipt_id IS NULL AND receipt_sha256 IS NULL) OR (receipt_id IS NOT NULL AND receipt_sha256 IS NOT NULL)",
        name="ck_arch_receipt_pair",
    ),
    CheckConstraint(
        "state<>'ready' OR (safe_error IS NULL AND template_sha256 IS NOT NULL AND css_sha256 IS NOT NULL AND chart_sha256 IS NOT NULL AND view_sha256 IS NOT NULL AND artifact_id IS NOT NULL AND artifact_sha256 IS NOT NULL AND byte_count IS NOT NULL AND receipt_id IS NOT NULL AND receipt_sha256 IS NOT NULL)",
        name="ck_arch_ready",
    ),
)

local_dashboard_archive_institution = _table(
    "archive_institution",
    _s("archive_id", 64, pk=True),
    _s("institution_id", pk=True),
    ForeignKeyConstraint(
        ["archive_id"], [local_dashboard_archive.c.archive_id], name="fk_arch_inst_header"
    ),
    CheckConstraint(
        "institution_id IN ('100570000001','101590000109')", name="ck_arch_inst_allowed"
    ),
)

local_dashboard_archive_filter = _table(
    "archive_filter",
    _s("archive_id", 64, pk=True),
    _s("dimension", 32, pk=True),
    Column("ordinal", BIGINT(unsigned=True), primary_key=True, nullable=False),
    _s("key_sha256", 64),
    _s("source_value", 128, null=True),
    _s("merchant_institution_id", 128, null=True),
    _s("merchant_id", 255, null=True),
    UniqueConstraint("archive_id", "dimension", "key_sha256", name="uq_arch_filter_key"),
    ForeignKeyConstraint(
        ["archive_id"], [local_dashboard_archive.c.archive_id], name="fk_arch_filter_header"
    ),
    ForeignKeyConstraint(
        ["archive_id", "merchant_institution_id"],
        [
            local_dashboard_archive_institution.c.archive_id,
            local_dashboard_archive_institution.c.institution_id,
        ],
        name="fk_arch_filter_merchant",
    ),
    CheckConstraint(
        "dimension IN ('payment_channel_ids','owning_channel_ids','merchant_keys','currencies','card_types','payment_type_ids','three_ds_tags')",
        name="ck_arch_filter_dimension",
    ),
    CheckConstraint("ordinal<100", name="ck_arch_filter_ordinal"),
    CheckConstraint(
        "(dimension='merchant_keys' AND source_value IS NULL AND merchant_institution_id IS NOT NULL AND merchant_id IS NOT NULL) OR (dimension<>'merchant_keys' AND source_value IS NOT NULL AND merchant_institution_id IS NULL AND merchant_id IS NULL)",
        name="ck_arch_filter_arity",
    ),
    CheckConstraint(
        "dimension<>'currencies' OR REGEXP_LIKE(source_value,'^[A-Z]{3}$','c')",
        name="ck_arch_filter_currency",
    ),
)

local_dashboard_archive_audit = _table(
    "archive_audit",
    _s("event_id", 64, pk=True),
    _s("archive_id", 64),
    _s("actor_ref"),
    _s("snapshot_id", 64),
    _s("query_sha256", 64),
    _s("correlation_id"),
    _s("purpose", 64),
    _s("kind", 32),
    _s("field_policy", 64),
    _n("byte_limit"),
    Column("occurred_at_utc", UTCDateTime(), nullable=False),
    Column("expires_at_utc", UTCDateTime(), nullable=False),
    ForeignKeyConstraint(
        ["archive_id", "actor_ref", "snapshot_id", "query_sha256"],
        [
            local_dashboard_archive.c.archive_id,
            local_dashboard_archive.c.actor_ref,
            local_dashboard_archive.c.snapshot_id,
            local_dashboard_archive.c.query_sha256,
        ],
        name="fk_arch_audit_identity",
    ),
    CheckConstraint(
        "purpose='current_filtered_dashboard' AND kind='download' AND field_policy='aggregate_dashboard.v1' AND byte_limit=20971520",
        name="ck_arch_audit_policy",
    ),
    CheckConstraint("occurred_at_utc<expires_at_utc", name="ck_arch_audit_times"),
)

Index(
    "ix_arch_due",
    local_dashboard_archive.c.state,
    local_dashboard_archive.c.lease_expires_at_utc,
    local_dashboard_archive.c.created_at_utc,
)
Index("ix_arch_expiry", local_dashboard_archive.c.expires_at_utc)
Index("ix_arch_snapshot", local_dashboard_archive.c.snapshot_id)
Index(
    "ix_arch_filter_merchant",
    local_dashboard_archive_filter.c.archive_id,
    local_dashboard_archive_filter.c.merchant_institution_id,
)
Index(
    "ix_arch_audit_identity",
    local_dashboard_archive_audit.c.archive_id,
    local_dashboard_archive_audit.c.actor_ref,
    local_dashboard_archive_audit.c.snapshot_id,
    local_dashboard_archive_audit.c.query_sha256,
)
Index(
    "ix_arch_audit_lookup",
    local_dashboard_archive_audit.c.archive_id,
    local_dashboard_archive_audit.c.occurred_at_utc,
)

for _tbl in archive_metadata.tables.values():
    _suffix = _tbl.name.removeprefix("local_dashboard_archive").strip("_") or "header"
    _tbl.primary_key.name = f"pk_arch_{_suffix}"
    for _col in _tbl.c:
        if isinstance(_col.type, VARCHAR):
            _tbl.append_constraint(
                CheckConstraint(f"{_col.name}<>''", name=f"ck_arch_{_suffix}_{_col.name}_text")
            )
        if isinstance(_col.type, BIGINT):
            _tbl.append_constraint(
                CheckConstraint(
                    f"{_col.name}>=0 AND {_col.name}<=18446744073709551615",
                    name=f"ck_arch_{_suffix}_{_col.name}_n",
                )
            )
        if _col.name.endswith("_sha256") or _col.name == "snapshot_id":
            _tbl.append_constraint(
                CheckConstraint(
                    f"REGEXP_LIKE({_col.name},'^[0-9a-f]{{64}}$','c')",
                    name=f"ck_arch_{_suffix}_{_col.name}_h",
                )
            )
