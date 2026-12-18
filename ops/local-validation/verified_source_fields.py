"""Bounded, allowlisted source parsing; no acquisition or persistence."""

from datetime import datetime
import json
import re

from cardbi.contracts.source_security import contains_prohibited_pan

_MAX_INPUT_BYTES = 1024 * 1024
_FIELDS = (('issuer', 'issuer_name', 256), ('issuerCountryCode', 'issuer_country_code', 16))


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Invalid issuer source')
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise ValueError('Invalid issuer source')


def _pan(value: str) -> bool:
    # The shared primitive checks whole candidates; also inspect embedded runs.
    return contains_prohibited_pan(value) or any(
        contains_prohibited_pan(match.group())
        for match in re.finditer(r'\d(?:[ -]?\d){11,18}', value)
    )


def parse_issuer_fields(value: str | None) -> tuple[dict[str, str | None], dict[str, str]]:
    """Return only verified paths and per-field missing/null/blank/value quality."""
    fields: dict[str, str | None] = {target: None for _, target, _ in _FIELDS}
    quality = dict.fromkeys(fields, 'blank')
    if value is None:
        return fields, quality
    if not isinstance(value, str) or len(value) > _MAX_INPUT_BYTES:
        raise ValueError('Invalid issuer source')
    try:
        if len(value.encode('utf-8')) > _MAX_INPUT_BYTES:
            raise ValueError
        if not value.strip():
            return fields, quality
        data = json.loads(value, object_pairs_hook=_object, parse_constant=_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError('Invalid issuer source') from None
    if data is None:
        return fields, dict.fromkeys(fields, 'null')
    if not isinstance(data, dict):
        raise ValueError('Invalid issuer source')
    if 'issuerCardInfo' not in data:
        return fields, dict.fromkeys(fields, 'missing_key')
    nested = data['issuerCardInfo']
    if nested is None:
        return fields, dict.fromkeys(fields, 'null')
    if not isinstance(nested, dict):
        raise ValueError('Invalid issuer source')
    for source, target, limit in _FIELDS:
        if source not in nested:
            quality[target] = 'missing_key'
            continue
        leaf = nested[source]
        if leaf is None:
            quality[target] = 'null'
            continue
        if not isinstance(leaf, str) or len(leaf) > limit or _pan(leaf):
            raise ValueError('Invalid issuer source')
        if leaf.strip():
            fields[target] = leaf
            quality[target] = 'value'
    return fields, quality


def parse_activation_source(value: str | None) -> str | None:
    """Validate ISO source text while preserving its offset and representation."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('Invalid activation source')
    if not value.strip():
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise ValueError('Invalid activation source') from None
    return value
