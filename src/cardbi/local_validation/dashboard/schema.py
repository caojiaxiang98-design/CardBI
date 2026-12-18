"""l03-only relational dashboard storage; no mutation of l01/l02 inventories.

Input headers exist even for zero members. Members and manifest dependencies are
separate relations. Pending build institutions cannot depend on future inputs.
No authority is conferred by these tables; receipt/retention/fencing checks belong
to the later authenticated writer. All foreign keys restrict evidence deletion.
"""

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    MetaData,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import BIGINT, DECIMAL, VARCHAR
from sqlalchemy.sql.schema import SchemaItem

from cardbi.local_validation.schema import UTCDateTime, local_input_version, local_ods_row_version

dashboard_metadata = MetaData()


def _s(
    name: str,
    length: int = 128,
    *,
    pk: bool = False,
    null: bool = False,
    ref: Column[str] | None = None,
) -> Column[str]:
    links = (ForeignKey(ref),) if ref is not None else ()
    return Column(
        name, VARCHAR(length, collation="utf8mb4_0900_bin"), *links, primary_key=pk, nullable=null
    )


def _n(name: str) -> Column[int]:
    return Column(name, BIGINT(unsigned=True), nullable=False)


def _table(name: str, *items: SchemaItem) -> Table:
    return Table(
        "local_dashboard_" + name,
        dashboard_metadata,
        *items,
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
    )


def _scope(owner: str) -> tuple[SchemaItem, ...]:
    return (
        _s("scope_sha256", 64),
        Column("window_start", Date, nullable=False),
        Column("window_end", Date, nullable=False),
        Column("comparison_start", Date),
        Column("comparison_end", Date),
        CheckConstraint("window_start<=window_end", name=f"ck_dash_{owner}_scope_order"),
        CheckConstraint(
            "(comparison_start IS NULL AND comparison_end IS NULL AND "
            "TO_DAYS(window_end)-TO_DAYS(window_start)<31) OR "
            "(comparison_start IS NOT NULL AND comparison_end IS NOT NULL AND "
            "comparison_start<=comparison_end AND comparison_end<window_start AND "
            "TO_DAYS(window_end)-TO_DAYS(window_start)="
            "TO_DAYS(comparison_end)-TO_DAYS(comparison_start) AND "
            "TO_DAYS(window_end)-TO_DAYS(window_start)<15)",
            name=f"ck_dash_{owner}_scope_comparison",
        ),
    )


local_dashboard_dataset = _table(
    "dataset",
    _s("snapshot_id", 64, pk=True),
    _s("actor_ref"),
    _s("dataset_version", 64),
    *_scope("dataset"),
    _s("dataset_sha256", 64),
    _s("manifest_sha256", 64),
    _s("dependency_sha256", 64),
    _n("input_count"),
    _n("member_count"),
    _n("cell_count"),
    Column("cutoff_utc", UTCDateTime(), nullable=False),
    _s("source_time_state", 32),
    _s("amount_distribution_state", 32),
    Column("created_at_utc", UTCDateTime(), nullable=False),
    Column("expires_at_utc", UTCDateTime(), nullable=False),
    _s("publication_receipt_id", 128, null=True),
    _s("publication_receipt_sha256", 64, null=True),
    UniqueConstraint(
        "snapshot_id", "actor_ref", "scope_sha256", name="uq_dash_dataset_actor_scope"
    ),
    UniqueConstraint("publication_receipt_id", name="uq_dash_dataset_receipt"),
    CheckConstraint(
        "dataset_version='cardbi.dashboard-dataset.v1'", name="ck_dash_dataset_version"
    ),
    CheckConstraint("source_time_state='timezone_unconfirmed'", name="ck_dash_dataset_time_state"),
    CheckConstraint(
        "amount_distribution_state IN ('available','degraded','unavailable')",
        name="ck_dash_dataset_distribution",
    ),
    CheckConstraint(
        "cutoff_utc<=created_at_utc AND created_at_utc<expires_at_utc", name="ck_dash_dataset_times"
    ),
    CheckConstraint(
        "(publication_receipt_id IS NULL AND publication_receipt_sha256 IS NULL) OR "
        "(publication_receipt_id IS NOT NULL AND publication_receipt_sha256 IS NOT NULL)",
        name="ck_dash_dataset_receipt",
    ),
)

local_dashboard_input = _table(
    "input",
    _s("snapshot_id", 64, pk=True, ref=local_dashboard_dataset.c.snapshot_id),
    _s("input_version_id", 128, pk=True, ref=local_input_version.c.input_version_id),
    _s("source", 64),
    _s("institution_id"),
    Column("business_date", Date, nullable=False),
    _s("run_id", 64),
    _s("receipt_id", 128, ref=local_input_version.c.receipt_id),
    _s("raw_sha256", 64),
    _s("accepted_content_sha256", 64),
    _s("member_sha256", 64),
    _s("dependency_sha256", 64),
    Column("committed_at_utc", UTCDateTime(), nullable=False),
    *(
        _n(name)
        for name in (
            "raw_count",
            "parsed_count",
            "accepted_count",
            "duplicate_count",
            "conflict_count",
            "quarantined_count",
            "complete",
        )
    ),
    UniqueConstraint("snapshot_id", "institution_id", "business_date", name="uq_dash_input_unit"),
    UniqueConstraint(
        "snapshot_id",
        "input_version_id",
        "institution_id",
        "business_date",
        name="uq_dash_input_member_unit",
    ),
    CheckConstraint("source='card_order2.v1'", name="ck_dash_input_source"),
    CheckConstraint(
        "complete=1 AND conflict_count=0 AND quarantined_count=0", name="ck_dash_input_complete"
    ),
    CheckConstraint(
        "raw_count=parsed_count AND parsed_count=accepted_count+duplicate_count",
        name="ck_dash_input_counts",
    ),
)

local_dashboard_member = _table(
    "member",
    _s("snapshot_id", 64, pk=True),
    _s("input_version_id", 128, pk=True),
    _s("row_version_id", 64, pk=True, ref=local_ods_row_version.c.row_version_id),
    _s("canonical_digest", 64),
    Column("business_date", Date, nullable=False),
    _s("institution_id"),
    ForeignKeyConstraint(
        ["snapshot_id", "input_version_id", "institution_id", "business_date"],
        [
            local_dashboard_input.c.snapshot_id,
            local_dashboard_input.c.input_version_id,
            local_dashboard_input.c.institution_id,
            local_dashboard_input.c.business_date,
        ],
        name="fk_dash_member_input",
    ),
)

local_dashboard_dependency = _table(
    "dependency",
    _s("snapshot_id", 64, pk=True, ref=local_dashboard_dataset.c.snapshot_id),
    _s("kind", 128, pk=True),
    _s("version", 64),
    _s("sha256", 64),
)

# Caller-supplied approved definitions are part of the immutable dataset; their
# exact edges cannot be reconstructed from bucket labels or dependency hashes.
local_dashboard_bucket = _table(
    "bucket",
    _s("snapshot_id", 64, pk=True, ref=local_dashboard_dataset.c.snapshot_id),
    _s("currency", 3, pk=True),
    Column("edge_ordinal", BIGINT(unsigned=True), primary_key=True),
    Column("lower_bound", DECIMAL(65, 2), nullable=False),
    _s("definition_version", 64),
    _s("approval_sha256", 64),
    CheckConstraint("REGEXP_LIKE(currency,'^[A-Z]{3}$','c')", name="ck_dash_bucket_currency"),
    CheckConstraint("approval_sha256<>'" + "0" * 64 + "'", name="ck_dash_bucket_approval"),
)

local_dashboard_cell = _table(
    "cell",
    _s("snapshot_id", 64, pk=True, ref=local_dashboard_dataset.c.snapshot_id),
    _s("cell_id", 64, pk=True),
    Column("business_date", Date, nullable=False),
    _n("source_hour"),
    _s("institution_id"),
    _s("payment_channel_id"),
    _s("owning_channel_id"),
    _s("merchant_id", 255),
    _s("currency", 3),
    _s("transaction_type"),
    _s("card_type"),
    _s("bin6"),
    _s("three_ds_tag"),
    _s("payment_type_id"),
    _s("response_code"),
    _s("bucket_label", 255),
    _s("bucket_version", 64),
    _n("success_count"),
    _n("failed_count"),
    Column("attempt_amount", DECIMAL(65, 2), nullable=False),
    Column("success_amount", DECIMAL(65, 2), nullable=False),
    ForeignKeyConstraint(
        ["snapshot_id", "institution_id", "business_date"],
        [
            local_dashboard_input.c.snapshot_id,
            local_dashboard_input.c.institution_id,
            local_dashboard_input.c.business_date,
        ],
        name="fk_dash_cell_unit",
    ),
    CheckConstraint("source_hour<=23", name="ck_dash_cell_hour"),
    CheckConstraint(
        "attempt_amount>=0 AND success_amount>=0 AND success_amount<=attempt_amount",
        name="ck_dash_cell_money",
    ),
    CheckConstraint(
        "success_count+failed_count<=18446744073709551615", name="ck_dash_cell_population"
    ),
    CheckConstraint("REGEXP_LIKE(currency,'^[A-Z]{3}$','c')", name="ck_dash_cell_currency"),
)

local_dashboard_pointer = _table(
    "pointer",
    _s("actor_ref", pk=True),
    _s("scope_sha256", 64, pk=True),
    _s("snapshot_id", 64),
    _n("generation"),
    Column("updated_at_utc", UTCDateTime(), nullable=False),
    ForeignKeyConstraint(
        ["snapshot_id", "actor_ref", "scope_sha256"],
        [
            local_dashboard_dataset.c.snapshot_id,
            local_dashboard_dataset.c.actor_ref,
            local_dashboard_dataset.c.scope_sha256,
        ],
        name="fk_dash_pointer_target",
    ),
)

local_dashboard_build = _table(
    "build",
    _s("build_id", 64, pk=True),
    _s("actor_ref"),
    *_scope("build"),
    _s("state", 32),
    _s("idempotency_key_sha256", 64),
    _s("payload_sha256", 64),
    _n("expected_generation"),
    _n("lease_generation"),
    _s("lease_owner", null=True),
    Column("lease_expires_at_utc", UTCDateTime()),
    Column("created_at_utc", UTCDateTime(), nullable=False),
    Column("expires_at_utc", UTCDateTime(), nullable=False),
    _s("snapshot_id", 64, null=True, ref=local_dashboard_dataset.c.snapshot_id),
    UniqueConstraint("actor_ref", "idempotency_key_sha256", name="uq_dash_build_actor_key"),
    CheckConstraint(
        "state IN ('queued','running','succeeded','failed','expired','unknown')",
        name="ck_dash_build_state",
    ),
    CheckConstraint("created_at_utc<expires_at_utc", name="ck_dash_build_times"),
    CheckConstraint(
        "(lease_owner IS NULL AND lease_expires_at_utc IS NULL) OR "
        "(lease_owner IS NOT NULL AND lease_expires_at_utc IS NOT NULL)",
        name="ck_dash_build_lease",
    ),
    CheckConstraint("state<>'succeeded' OR snapshot_id IS NOT NULL", name="ck_dash_build_result"),
)

local_dashboard_build_institution = _table(
    "build_institution",
    _s("build_id", 64, pk=True, ref=local_dashboard_build.c.build_id),
    _s("institution_id", pk=True),
)

# Immutable commit evidence is separate from staged headers and the mutable
# latest pointer. Only the publication CAS transaction inserts this relation.
local_dashboard_publication = _table(
    "publication",
    _s("snapshot_id", 64, pk=True),
    _s("build_id", 64, ref=local_dashboard_build.c.build_id),
    _s("actor_ref"),
    _s("scope_sha256", 64),
    _n("expected_generation"),
    _n("generation"),
    _n("lease_generation"),
    _s("owner_sha256", 64),
    _s("receipt_id", 128),
    _s("receipt_sha256", 64),
    _s("dataset_sha256", 64),
    _s("manifest_sha256", 64),
    _s("member_sha256", 64),
    _s("dependency_sha256", 64),
    _n("input_count"),
    _n("member_count"),
    _n("cell_count"),
    _n("dependency_count"),
    Column("published_at_utc", UTCDateTime(), nullable=False),
    UniqueConstraint("build_id", name="uq_dash_publication_build"),
    UniqueConstraint("receipt_id", name="uq_dash_publication_receipt"),
    UniqueConstraint(
        "actor_ref", "scope_sha256", "generation", name="uq_dash_publication_generation"
    ),
    ForeignKeyConstraint(
        ["snapshot_id", "actor_ref", "scope_sha256"],
        [
            local_dashboard_dataset.c.snapshot_id,
            local_dashboard_dataset.c.actor_ref,
            local_dashboard_dataset.c.scope_sha256,
        ],
        name="fk_dash_publication_snapshot",
    ),
    CheckConstraint("generation=expected_generation+1", name="ck_dash_publication_generation"),
)
Index(
    "ix_dash_publication_snapshot",
    local_dashboard_publication.c.snapshot_id,
    local_dashboard_publication.c.actor_ref,
    local_dashboard_publication.c.scope_sha256,
)

# Unreleased l03 refinement. Planned identity precedes the candidate header;
# these INSERT-only relations are integrity/retention links, not source authority.
local_dashboard_build_freeze = _table(
    "build_freeze",
    _s("build_id", 64, pk=True, ref=local_dashboard_build.c.build_id),
    _s("freeze_version", 64),
    _s("request_sha256", 64),
    _s("planned_snapshot_id", 64),
    _s("payload_sha256", 64),
    _n("expected_generation"),
    _n("input_count"),
    _n("dependency_count"),
    _n("bucket_count"),
    _s("source_time_state", 32),
    Column("cutoff_utc", UTCDateTime(), nullable=False),
    Column("frozen_at_utc", UTCDateTime(), nullable=False),
    _n("frozen_by_fence"),
    UniqueConstraint("planned_snapshot_id", name="uq_dash_freeze_snapshot"),
    CheckConstraint(
        "freeze_version='cardbi.dashboard-build-freeze.v1'", name="ck_dash_freeze_version"
    ),
    CheckConstraint("input_count>=1 AND input_count<=62", name="ck_dash_freeze_inputs"),
    CheckConstraint(
        "dependency_count>=1 AND dependency_count<=32", name="ck_dash_freeze_dependencies"
    ),
    CheckConstraint("bucket_count=0", name="ck_dash_freeze_no_buckets"),
    CheckConstraint("source_time_state='timezone_unconfirmed'", name="ck_dash_freeze_time_state"),
    CheckConstraint("cutoff_utc<=frozen_at_utc", name="ck_dash_freeze_times"),
    CheckConstraint("frozen_by_fence>=1", name="ck_dash_freeze_fence"),
    CheckConstraint(
        "REGEXP_LIKE(planned_snapshot_id,'^[0-9a-f]{64}$','c')",
        name="ck_dash_freeze_snapshot_hash",
    ),
)

local_dashboard_build_input = _table(
    "build_input",
    _s("build_id", 64, pk=True, ref=local_dashboard_build_freeze.c.build_id),
    _s("input_version_id", 128, pk=True, ref=local_input_version.c.input_version_id),
    _s("source", 64),
    _s("institution_id", 128),
    Column("business_date", Date, nullable=False),
    _s("receipt_id", 128),
    _s("receipt_sha256", 64),
    UniqueConstraint(
        "build_id", "source", "institution_id", "business_date", name="uq_dash_build_input_unit"
    ),
    ForeignKeyConstraint(
        ["build_id", "institution_id"],
        [
            local_dashboard_build_institution.c.build_id,
            local_dashboard_build_institution.c.institution_id,
        ],
        name="fk_dash_build_input_institution",
    ),
    CheckConstraint("source='card_order2.v1'", name="ck_dash_build_input_source"),
)
Index("ix_dash_build_input_version", local_dashboard_build_input.c.input_version_id)
# Explicit support avoids accepting a permanent unowned implicit FK index.
Index(
    "ix_dash_build_input_institution",
    local_dashboard_build_input.c.build_id,
    local_dashboard_build_input.c.institution_id,
)

local_dashboard_build_dependency = _table(
    "build_dependency",
    _s("build_id", 64, pk=True, ref=local_dashboard_build_freeze.c.build_id),
    _s("kind", 128, pk=True),
    _s("version", 64),
    _s("sha256", 64),
)
for _freeze_table in (
    local_dashboard_build_freeze,
    local_dashboard_build_input,
    local_dashboard_build_dependency,
):
    for _freeze_column in _freeze_table.c:
        if isinstance(_freeze_column.type, VARCHAR):
            _freeze_table.append_constraint(
                CheckConstraint(
                    f"{_freeze_column.name}<>''",
                    name=f"ck_dsh_{_freeze_table.name.removeprefix('local_dashboard_')}_{_freeze_column.name}_text",
                )
            )
        if isinstance(_freeze_column.type, BIGINT):
            _freeze_table.append_constraint(
                CheckConstraint(
                    f"{_freeze_column.name}<=18446744073709551615",
                    name=f"ck_dsh_{_freeze_table.name.removeprefix('local_dashboard_')}_{_freeze_column.name}_max",
                )
            )

Index("ix_dash_dataset_expiry", local_dashboard_dataset.c.expires_at_utc)
Index("ix_dash_input_version", local_dashboard_input.c.input_version_id)
Index("ix_dash_input_receipt", local_dashboard_input.c.receipt_id)
Index("ix_dash_member_row", local_dashboard_member.c.row_version_id)
Index(
    "ix_dash_member_input",
    local_dashboard_member.c.snapshot_id,
    local_dashboard_member.c.input_version_id,
    local_dashboard_member.c.institution_id,
    local_dashboard_member.c.business_date,
)
Index(
    "ix_dash_cell_scope",
    local_dashboard_cell.c.snapshot_id,
    local_dashboard_cell.c.business_date,
    local_dashboard_cell.c.institution_id,
    local_dashboard_cell.c.currency,
    local_dashboard_cell.c.payment_channel_id,
)
Index(
    "ix_dash_cell_unit",
    local_dashboard_cell.c.snapshot_id,
    local_dashboard_cell.c.institution_id,
    local_dashboard_cell.c.business_date,
)
Index(
    "ix_dash_pointer_target",
    local_dashboard_pointer.c.snapshot_id,
    local_dashboard_pointer.c.actor_ref,
    local_dashboard_pointer.c.scope_sha256,
)
Index(
    "ix_dash_build_due",
    local_dashboard_build.c.state,
    local_dashboard_build.c.lease_expires_at_utc,
    local_dashboard_build.c.created_at_utc,
)
Index("ix_dash_build_snapshot", local_dashboard_build.c.snapshot_id)

# All counts and digests are constrained on storage as well as at DTO boundaries.
for _tbl in dashboard_metadata.tables.values():
    _suffix = _tbl.name.removeprefix("local_dashboard_")
    _tbl.primary_key.name = f"pk_dsh_{_suffix}"
    for _fk in _tbl.foreign_key_constraints:
        if _fk.name is None:
            _fk.name = f"fk_dsh_{_suffix}_{_fk.elements[0].parent.name}"
    for _col in _tbl.c:
        if isinstance(_col.type, BIGINT):
            _tbl.append_constraint(
                CheckConstraint(f"{_col.name}>=0", name=f"ck_dsh_{_suffix}_{_col.name}_n")
            )
        if _col.name.endswith(("sha256", "digest")) or _col.name in (
            "snapshot_id",
            "cell_id",
            "input_version_id",
            "row_version_id",
        ):
            _tbl.append_constraint(
                CheckConstraint(
                    f"REGEXP_LIKE({_col.name},'^[0-9a-f]{{64}}$','c')",
                    name=f"ck_dsh_{_suffix}_{_col.name}_h",
                )
            )
    if "institution_id" in _tbl.c:
        _tbl.append_constraint(
            CheckConstraint(
                "institution_id IN ('100570000001','101590000109')",
                name=f"ck_dsh_{_suffix}_institution",
            )
        )
