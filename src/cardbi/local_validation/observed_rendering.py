"""Self-contained local HTML of observed exports; no API or publication pointer."""

import base64
import hashlib
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined


def _script_hash(value: str) -> str:
    return base64.b64encode(hashlib.sha256(value.encode()).digest()).decode("ascii")


def render_observed_report(model: dict[str, Any]) -> bytes:
    if (
        model.get("schema") != "cardbi.observed-report"
        or model.get("coverage") != "unverified" or model.get("nonformal") is not True
        or model.get("authoritative_total") is not None
    ):
        raise ValueError("INVALID_OBSERVED_REPORT")
    root = Path(__file__).parents[1] / "web"
    vendor = (root / "static/vendor/echarts.min.js").read_text(encoding="utf-8")
    controller = (root / "static/observed-report.js").read_text(encoding="utf-8")
    if "</script" in vendor.lower() or "</script" in controller.lower():
        raise ValueError("INVALID_OBSERVED_REPORT_ASSET")
    environment = Environment(
        loader=FileSystemLoader(root / "templates"), autoescape=True, undefined=StrictUndefined
    )
    return environment.get_template("local_validation/observed_report.html").render(
        model=model, vendor=vendor, controller=controller,
        vendor_hash=_script_hash(vendor), controller_hash=_script_hash(controller),
    ).encode("utf-8")
