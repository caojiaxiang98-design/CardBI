"""Compatibility exports for the dependency-light source schema."""

from cardbi.contracts.card_order2 import (
    CARD_ORDER2_COLUMNS as CARD_ORDER2_COLUMNS,
    CARD_ORDER2_COLUMN_INDEX as CARD_ORDER2_COLUMN_INDEX,
    CARD_ORDER2_SCHEMA_VERSION as CARD_ORDER2_SCHEMA_VERSION,
    CARD_ORDER2_PARSER_VERSION as CARD_ORDER2_PARSER_VERSION,
    CARD_ORDER2_DEDUP_VERSION as CARD_ORDER2_DEDUP_VERSION,
    CardOrder2SchemaError as CardOrder2SchemaError,
    validate_card_order2_columns as validate_card_order2_columns,
)
