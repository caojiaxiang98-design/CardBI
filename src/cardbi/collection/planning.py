"""Plan bounded source windows from enabled collection configuration."""

from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
from typing import Any


def load_configuration(path: Path) -> tuple[dict[str, Any], str]:
    data = path.read_bytes()
    return json.loads(data), hashlib.sha256(data).hexdigest()


def plan(config: dict[str, Any], start: date, end: date, profiles: list[str],
         institution: str | None, channel: str | None, observation_date: date
         ) -> list[dict[str, Any]]:
    if end < start or (end - start).days >= 366:
        raise ValueError("Select an inclusive range of 1 to 366 days")
    enabled = config["backend_collection"]
    if set(profiles) - {source["profile"] for source in enabled}:
        raise ValueError("Requested profile is not enabled")
    sources = {**config["source_profiles"], **config["validated_dimensions"]}
    units = []
    for entry in enabled:
        profile = entry["profile"]
        scope = entry["scope"]
        if profiles and profile not in profiles:
            continue
        if institution and scope.get("institution_id") != institution:
            continue
        if channel and scope.get("payment_channel_id") != channel:
            continue
        if profile in ("merchant", "mcc"):
            first = last = observation_date
        else:
            first, last = start, end
        window = 7 if sources[profile].get("source_lookback_days") else 1
        while first <= last:
            stop = min(first + timedelta(days=window - 1), last)
            units.append(dict(entry, start_date=first.isoformat(), end_date=stop.isoformat()))
            first = stop + timedelta(days=1)
    if not units:
        raise ValueError("The selected filters do not match any enabled source")
    return units
