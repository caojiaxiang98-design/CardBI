"""Authored revision-to-schema inventory; counts never substitute for exact names."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SchemaContract:
    revision: str
    report_tables: tuple[str, ...]
    report_routines: tuple[str, ...]
    published_views: tuple[str, ...]


REPORT_TABLES_09 = (
    "report_input_qualification",
    "report_qualification_input",
    "report_manifest",
    "report_manifest_input",
    "report_manifest_dependency",
    "report_build",
    "report_build_stage",
    "dwd_card_order_fact",
    "dwd_fact_lineage",
    "dws_transaction_cell",
    "dws_card_group_cell",
    "ads_report_metric",
    "ads_report_module",
    "ads_report_conclusion",
    "report_snapshot",
    "report_publication_pointer",
    "report_publication_audit",
)

REPORT_ROUTINES_09 = (
    "register_report_qualification",
    "begin_report_build",
    "store_report_dwd",
    "store_report_dws",
    "store_report_ads",
    "validate_report_build",
    "freeze_report_snapshot",
    "fail_report_build",
    "publish_report_snapshot",
    "assert_report_downgrade_safe",
)

PUBLISHED_VIEWS_09 = (
    "published_report_snapshot",
    "published_report_metric",
    "published_report_module",
    "published_report_conclusion",
    "published_transaction_detail",
    "published_card_group_observation",
)

SCHEMA_CONTRACTS = {
    "20261008_08": SchemaContract("20261008_08", (), (), ()),
    "20261009_09": SchemaContract(
        "20261009_09",
        REPORT_TABLES_09,
        REPORT_ROUTINES_09,
        PUBLISHED_VIEWS_09,
    ),
}


def schema_contract(revision: str) -> SchemaContract:
    try:
        return SCHEMA_CONTRACTS[revision]
    except KeyError as error:
        raise ValueError("report.schema_revision_unknown") from error
