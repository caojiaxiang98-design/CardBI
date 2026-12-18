"""Immutable pure-query results; raw after keys confer no cursor authority."""

from dataclasses import dataclass, field
from cardbi.local_validation.contracts import LocalMerchantKey, _LocalContract

OptionKey = str | LocalMerchantKey
DIMENSIONS = (
    "payment_channel_ids",
    "owning_channel_ids",
    "merchant_keys",
    "currencies",
    "card_types",
    "payment_type_ids",
    "three_ds_tags",
)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardOption(_LocalContract):
    value: OptionKey
    label: str


@dataclass(frozen=True, slots=True, repr=False)
class DashboardOptionPage(_LocalContract):
    snapshot_id: str
    dataset_sha256: str
    query_sha256: str
    dimension: str
    options: tuple[DashboardOption, ...]
    selected: tuple[DashboardOption, ...]
    next_after: OptionKey | None
    version: str = field(default="cardbi.dashboard-options.v1", init=False)
