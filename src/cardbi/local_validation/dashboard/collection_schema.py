"""l04-only collection/health relations. Structural storage is not authority.

No baseline metadata mutation, source calls, readiness constructor or consent
confirmation implementation. Cross-row scope completeness/immutability and the
guarded shared confirmation transaction belong to Task5b.
"""

from sqlalchemy import (
    Boolean,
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
from cardbi.local_validation.schema import UTCDateTime, local_control_request, local_job, local_plan
from .contracts import CollectionState, VERSION
from .schema import local_dashboard_build, local_dashboard_dataset

collection_metadata = MetaData()


def _s(name: str, length: int = 128, *, pk: bool = False, null: bool = False) -> Column[str]:
    return Column(
        name, VARCHAR(length, collation="utf8mb4_0900_bin"), primary_key=pk, nullable=null
    )


def _n(name: str) -> Column[int]:
    return Column(name, BIGINT(unsigned=True), nullable=False)


def _table(name: str, *items: SchemaItem) -> Table:
    return Table(
        "local_dashboard_" + name,
        collection_metadata,
        *items,
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
    )


def _binding() -> tuple[SchemaItem, ...]:
    return (
        _s("binding_generation"),
        *(
            _s(name, 64)
            for name in (
                "binding_sha256",
                "schema_sha256",
                "grants_sha256",
                "artifact_sha256",
                "capability_sha256",
                "policy_sha256",
            )
        ),
    )


_ERRORS = ",".join(repr(code.value) for code in LocalErrorCode)

local_collection_health = _table(
    "worker_health",
    _s("health_id", 64, pk=True),
    _s("worker_ref"),
    _s("source", 64),
    _s("account_key", 64),
    _s("generation_sha256", 64),
    *_binding(),
    Column("verified_at_utc", UTCDateTime(), nullable=False),
    Column("heartbeat_at_utc", UTCDateTime(), nullable=False),
    Column("expires_at_utc", UTCDateTime(), nullable=False),
    Column("ready", Boolean(), nullable=False),
    _s("safe_error", 64, null=True),
    _s("observed_cli_version", 128, null=True),
    UniqueConstraint("generation_sha256", name="uq_coll_health_generation"),
    UniqueConstraint("health_id", "generation_sha256", name="uq_coll_health_identity"),
    CheckConstraint("ready IN (0,1)", name="ck_coll_health_boolean"),
    CheckConstraint(
        "verified_at_utc<=heartbeat_at_utc AND heartbeat_at_utc<expires_at_utc AND "
        "expires_at_utc<=heartbeat_at_utc+INTERVAL 15 SECOND",
        name="ck_coll_health_freshness",
    ),
    CheckConstraint(
        "(ready=1 AND safe_error IS NULL) OR (ready=0 AND safe_error IS NOT NULL)",
        name="ck_coll_health_result",
    ),
    CheckConstraint(f"safe_error IN ({_ERRORS})", name="ck_coll_health_safe_error"),
)

local_collection_request = _table(
    "collection_request",
    _s("request_id", 64, pk=True),
    _s("actor_ref"),
    _s("version", 64),
    _s("idempotency_key_sha256", 64),
    _s("payload_sha256", 64),
    _s("scope_sha256", 64),
    Column("window_start", Date, nullable=False),
    Column("window_end", Date, nullable=False),
    _n("institution_count"),
    _n("unit_count"),
    Column("accepted_once", Boolean(), nullable=False),
    Column("submitted_at_utc", UTCDateTime(), nullable=False),
    Column("consent_expires_at_utc", UTCDateTime(), nullable=False),
    _s("state", 32),
    _s("correlation_id"),
    _s("safe_error", 64, null=True),
    _s("source", 64),
    _s("account_key", 64),
    _s("health_id", 64),
    _s("health_generation_sha256", 64),
    *_binding(),
    _s("lease_owner", null=True),
    _n("lease_generation"),
    Column("lease_expires_at_utc", UTCDateTime()),
    _s("control_request_id", 128, null=True),
    _s("plan_id", 128, null=True),
    _s("job_id", 128, null=True),
    _s("dashboard_build_id", 64, null=True),
    _s("dashboard_snapshot_id", 64, null=True),
    _s("receipt_id", 128, null=True),
    _s("receipt_sha256", 64, null=True),
    UniqueConstraint("actor_ref", "idempotency_key_sha256", name="uq_coll_request_key"),
    UniqueConstraint("job_id", name="uq_coll_request_job"),
    ForeignKeyConstraint(
        ["health_id", "health_generation_sha256"],
        [local_collection_health.c.health_id, local_collection_health.c.generation_sha256],
        name="fk_coll_request_health",
    ),
    ForeignKeyConstraint(
        ["control_request_id"], [local_control_request.c.request_id], name="fk_coll_request_control"
    ),
    ForeignKeyConstraint(["plan_id"], [local_plan.c.plan_id], name="fk_coll_request_plan"),
    ForeignKeyConstraint(["job_id"], [local_job.c.job_id], name="fk_coll_request_job"),
    ForeignKeyConstraint(
        ["dashboard_build_id"], [local_dashboard_build.c.build_id], name="fk_coll_request_build"
    ),
    ForeignKeyConstraint(
        ["dashboard_snapshot_id", "actor_ref", "scope_sha256"],
        [
            local_dashboard_dataset.c.snapshot_id,
            local_dashboard_dataset.c.actor_ref,
            local_dashboard_dataset.c.scope_sha256,
        ],
        name="fk_coll_request_snapshot",
    ),
    CheckConstraint(f"version='{VERSION}'", name="ck_coll_request_version"),
    CheckConstraint("accepted_once=1", name="ck_coll_request_consent"),
    CheckConstraint(
        "window_start<=window_end AND TO_DAYS(window_end)-TO_DAYS(window_start)<7",
        name="ck_coll_request_days",
    ),
    CheckConstraint(
        "window_end<'2026-08-01' OR window_start>'2026-08-07'", name="ck_coll_request_frozen"
    ),
    CheckConstraint(
        "institution_count>=1 AND institution_count<=2 AND unit_count>=1 AND unit_count<=14 AND "
        "((institution_count=1 AND unit_count=TO_DAYS(window_end)-TO_DAYS(window_start)+1) OR "
        "(institution_count=2 AND unit_count=(TO_DAYS(window_end)-TO_DAYS(window_start)+1)+(TO_DAYS(window_end)-TO_DAYS(window_start)+1)))",
        name="ck_coll_request_units",
    ),
    CheckConstraint(
        "consent_expires_at_utc=submitted_at_utc+INTERVAL 600 SECOND", name="ck_coll_request_expiry"
    ),
    CheckConstraint(
        "state IN (" + ",".join(repr(state.value) for state in CollectionState) + ")",
        name="ck_coll_request_state",
    ),
    CheckConstraint(f"safe_error IN ({_ERRORS})", name="ck_coll_request_safe_error"),
    CheckConstraint(
        "(lease_owner IS NULL AND lease_expires_at_utc IS NULL) OR "
        "(lease_owner IS NOT NULL AND lease_expires_at_utc IS NOT NULL AND "
        "lease_generation>0 AND submitted_at_utc<lease_expires_at_utc)",
        name="ck_coll_request_lease",
    ),
    CheckConstraint(
        "state IN ('queued','planning','confirmed','running') OR lease_owner IS NULL",
        name="ck_coll_request_terminal_lease",
    ),
    CheckConstraint(
        "job_id IS NULL OR (plan_id IS NOT NULL AND control_request_id IS NOT NULL)",
        name="ck_coll_request_job_link",
    ),
    CheckConstraint(
        "state IN ('queued','planning','failed','expired','unknown') OR job_id IS NOT NULL",
        name="ck_coll_request_confirmed",
    ),
    CheckConstraint(
        "dashboard_snapshot_id IS NULL OR dashboard_build_id IS NOT NULL",
        name="ck_coll_request_snapshot_pair",
    ),
    CheckConstraint(
        "state<>'succeeded' OR dashboard_snapshot_id IS NOT NULL", name="ck_coll_request_success"
    ),
    CheckConstraint(
        "(receipt_id IS NULL AND receipt_sha256 IS NULL) OR "
        "(receipt_id IS NOT NULL AND receipt_sha256 IS NOT NULL)",
        name="ck_coll_request_receipt",
    ),
)

local_collection_institution = _table(
    "collection_institution",
    _s("request_id", 64, pk=True),
    _s("institution_id", 128, pk=True),
    ForeignKeyConstraint(
        ["request_id"], [local_collection_request.c.request_id], name="fk_coll_institution_request"
    ),
)
local_collection_health_institution = _table(
    "health_institution",
    _s("health_id", 64, pk=True),
    _s("institution_id", 128, pk=True),
    ForeignKeyConstraint(
        ["health_id"], [local_collection_health.c.health_id], name="fk_coll_institution_health"
    ),
)

Index(
    "ix_coll_request_due",
    local_collection_request.c.state,
    local_collection_request.c.lease_expires_at_utc,
    local_collection_request.c.consent_expires_at_utc,
)
for _name, _columns in (
    ("control", ("control_request_id",)),
    ("plan", ("plan_id",)),
    ("build", ("dashboard_build_id",)),
    ("snapshot", ("dashboard_snapshot_id", "actor_ref", "scope_sha256")),
    ("health", ("health_id", "health_generation_sha256")),
):
    Index("ix_coll_request_" + _name, *(local_collection_request.c[name] for name in _columns))
Index(
    "ix_coll_health_fresh",
    local_collection_health.c.ready,
    local_collection_health.c.expires_at_utc,
    local_collection_health.c.heartbeat_at_utc,
)
Index(
    "ix_coll_health_worker",
    local_collection_health.c.worker_ref,
    local_collection_health.c.heartbeat_at_utc,
)

for _table_object in collection_metadata.tables.values():
    _suffix = {
        "local_dashboard_worker_health": "health",
        "local_dashboard_collection_request": "request",
        "local_dashboard_collection_institution": "institution",
        "local_dashboard_health_institution": "health_inst",
    }[_table_object.name]
    _table_object.primary_key.name = "pk_coll_" + _suffix
    for _column in _table_object.c:
        if isinstance(_column.type, VARCHAR):
            _table_object.append_constraint(
                CheckConstraint(
                    f"{_column.name}<>''", name=f"ck_coll_{_suffix}_{_column.name}_text"
                )
            )
        if isinstance(_column.type, BIGINT):
            _table_object.append_constraint(
                CheckConstraint(
                    f"{_column.name}>=0 AND {_column.name}<=18446744073709551615",
                    name=f"ck_coll_{_suffix}_{_column.name}_n",
                )
            )
        if _column.name.endswith("_sha256") or _column.name == "dashboard_snapshot_id":
            _table_object.append_constraint(
                CheckConstraint(
                    f"REGEXP_LIKE({_column.name},'^[0-9a-f]{{64}}$','c')",
                    name=f"ck_coll_{_suffix}_{_column.name}_h",
                )
            )
    if "institution_id" in _table_object.c:
        _table_object.append_constraint(
            CheckConstraint(
                "institution_id IN ('100570000001','101590000109')",
                name=f"ck_coll_{_suffix}_allowed",
            )
        )
    if "source" in _table_object.c:
        _table_object.append_constraint(
            CheckConstraint("source='card_order2.v1'", name=f"ck_coll_{_suffix}_source")
        )
        _table_object.append_constraint(
            CheckConstraint("account_key='cardbi-v220'", name=f"ck_coll_{_suffix}_account")
        )
