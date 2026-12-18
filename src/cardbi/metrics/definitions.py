"""Versioned metadata only. All executable statistics live in calculations.py.

Changing population, components, units or calculation precision requires a new
metric version. Digests bind this registry for report manifest dependencies.
"""

from hashlib import sha256

from cardbi.contracts.report_input import DependencyVersion, _canonical, _wire
from cardbi.contracts.report_metrics import MetricDefinition

BASE_GRAIN = (
    "business_date",
    "source_hour",
    "institution_id",
    "payment_channel_id",
    "owning_channel_id",
    "merchant_id",
    "currency",
    "transaction_type",
    "card_type",
    "bin6",
    "three_ds_tag",
    "payment_type_id",
    "response_code",
)

METRIC_DEFINITIONS_V1: tuple[MetricDefinition, ...] = (
    MetricDefinition("consumption.terminal_count", "v1", "消费:成功+失败", "count", BASE_GRAIN),
    MetricDefinition("consumption.success_count", "v1", "消费:成功", "count", BASE_GRAIN),
    MetricDefinition("consumption.failed_count", "v1", "消费:失败", "count", BASE_GRAIN),
    MetricDefinition(
        "consumption.terminal_success_rate",
        "v1",
        "消费:成功/(成功+失败); merged components; Decimal precision 80 HALF_EVEN",
        "ratio",
        BASE_GRAIN,
    ),
    MetricDefinition(
        "consumption.failed_rate",
        "v1",
        "消费:失败/(成功+失败); merged components; Decimal precision 80 HALF_EVEN",
        "ratio",
        BASE_GRAIN,
    ),
    MetricDefinition(
        "consumption.attempt_amount",
        "v1",
        "消费:成功+失败; exact DECIMAL(65,2)",
        "money",
        BASE_GRAIN,
    ),
    MetricDefinition(
        "consumption.success_amount", "v1", "消费:成功; exact DECIMAL(65,2)", "money", BASE_GRAIN
    ),
    MetricDefinition(
        "source.raw_count",
        "v1",
        "fixed selected input evidence: RAW occurrences",
        "count",
        ("input_version_id",),
    ),
    MetricDefinition(
        "source.parsed_count",
        "v1",
        "fixed selected input evidence: parsed occurrences",
        "count",
        ("input_version_id",),
    ),
    MetricDefinition(
        "source.accepted_count",
        "v1",
        "fixed selected input evidence: accepted members",
        "count",
        ("input_version_id",),
    ),
    MetricDefinition(
        "source.duplicate_ratio",
        "v1",
        "fixed input duplicate/parsed occurrences; Decimal precision 80 HALF_EVEN",
        "ratio",
        ("input_version_id",),
    ),
    MetricDefinition(
        "source.conflict_count",
        "v1",
        "fixed selected input evidence: conflicts",
        "count",
        ("input_version_id",),
    ),
    MetricDefinition(
        "source.quarantined_count",
        "v1",
        "fixed selected input evidence: quarantined",
        "count",
        ("input_version_id",),
    ),
    MetricDefinition(
        "source.field_completeness",
        "v1",
        "requires per-field present/eligible counts in input evidence; absent in S0",
        "ratio",
        ("input_version_id",),
    ),
    MetricDefinition(
        "dimension.share",
        "v1",
        "selected terminal consumption/base terminal consumption; exact subset; precision 80",
        "ratio",
        BASE_GRAIN,
    ),
    MetricDefinition(
        "response.description_coverage",
        "v1",
        "terminal消费 with nonblank nonunknown description/terminal消费; precision 80",
        "ratio",
        BASE_GRAIN,
    ),
    MetricDefinition(
        "card_group.observed_count",
        "v1",
        "terminal消费 known masked groups: scope-wide union; collision limitation",
        "observed_group_count",
        BASE_GRAIN,
    ),
)


def metric_dependencies() -> tuple[DependencyVersion, ...]:
    """Manifest-ready metadata digests, sorted by dependency kind."""
    return tuple(
        sorted(
            (
                DependencyVersion(
                    "metric:" + definition.metric_id,
                    definition.version,
                    sha256(
                        _canonical(
                            {
                                "domain": "cardbi.metric-definition.v1",
                                "definition": _wire(definition),
                            }
                        )
                    ).hexdigest(),
                )
                for definition in METRIC_DEFINITIONS_V1
            ),
            key=lambda item: item.kind,
        )
    )
