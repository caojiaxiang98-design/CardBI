"""Pinned same-origin UI assets and policy; no source or database authority."""

import hashlib
import json
from pathlib import Path

from tests.contract.test_local_pages import mounted, UI


def test_ui_assets_are_pinned_licensed_and_same_origin():
    vendor = Path(__file__).resolve().parents[2] / "src/cardbi/web/static/vendor"
    manifest = json.loads((vendor / "ui-manifest.json").read_text(encoding="utf-8"))
    test, ports, _ = mounted()
    for item in manifest["files"]:
        data = (vendor / item["file"]).read_bytes()
        assert len(data) == item["bytes"]
        assert hashlib.sha256(data).hexdigest() == item["sha256"]
        assert item["source_url"].startswith(
            ("https://registry.npmjs.org/", "https://raw.githubusercontent.com/tabler/tabler/")
        )
        response = test.get(UI + "/assets/vendor/" + item["file"])
        assert response.status_code == 200
        assert response.content == data
        if item["file"].endswith(".css"):
            assert b"@import" not in data
    assert b"Permission is hereby granted" in (vendor / "tabler.LICENSE").read_bytes()
    assert b"Apache License" in (vendor / "tom-select.LICENSE").read_bytes()
    html = test.get(UI + "/dashboard")
    assert "/assets/dashboard-shell.js" in html.text
    assert "unsafe-inline" not in html.headers["content-security-policy"]
    assert "https://" not in html.text
    assert ports.calls == [] and ports.source_calls == 0
