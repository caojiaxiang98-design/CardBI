"""Private observed artifact discovery and disclosure."""

import hashlib
import json

import pytest

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.local_validation.repository import LocalRepositoryError


ADMIN = Principal("admin", ApplicationRole.ADMINISTRATOR, ("001",))


def artifact(root):
    directory = root / "observed-test"
    directory.mkdir()
    html = b"<html>NONFORMAL</html>"
    model = {"schema": "cardbi.observed-report", "version": "v1", "nonformal": True,
             "coverage": "unverified", "authoritative_total": None,
             "provenance": {"raw_sha256": "a" * 64, "institution_id": "001",
                            "business_date": "2026-11-04"}}
    data = json.dumps(model).encode()
    manifest = {"schema": "cardbi.observed-report-artifact.v1", "nonformal": True,
                "review_contract": "cardbi.observed-report-reviewed.v1",
                "coverage": "unverified", "raw_sha256": "a" * 64,
                "observations_sha256": hashlib.sha256(data).hexdigest(),
                "report_sha256": hashlib.sha256(html).hexdigest()}
    (directory / "observations.json").write_bytes(data)
    (directory / "report.html").write_bytes(html)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory, html


def test_valid_catalog_and_no_paths(tmp_path):
    from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog
    _, html = artifact(tmp_path)
    catalog = ObservedReportCatalog(tmp_path)
    entries = catalog.list(ADMIN)
    assert len(entries) == 1
    assert entries[0]["coverage"] == "unverified"
    assert entries[0]["business_date"] == "2026-11-04"
    assert entries[0]["institution_id"] == "001"
    assert "date" not in entries[0]
    assert "institution" not in entries[0]
    assert str(tmp_path) not in json.dumps(entries)
    assert catalog.read_html(entries[0]["report_id"], ADMIN) == html


@pytest.mark.parametrize("file", ["report.html", "observations.json", "manifest.json"])
def test_tampered_artifact_is_not_disclosed(tmp_path, file):
    from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog
    directory, _ = artifact(tmp_path)
    (directory / file).write_bytes(b"forged")
    catalog = ObservedReportCatalog(tmp_path)
    assert catalog.list(ADMIN) == ()
    with pytest.raises(LocalRepositoryError) as caught:
        catalog.read_html(hashlib.sha256(directory.name.encode()).hexdigest(), ADMIN)
    assert caught.value.status_code == 404


def test_authorization_and_client_path_rejection(tmp_path):
    from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog
    directory, _ = artifact(tmp_path)
    catalog = ObservedReportCatalog(tmp_path)
    other = Principal("other", ApplicationRole.ADMINISTRATOR, ("002",))
    assert catalog.list(other) == ()
    with pytest.raises(LocalRepositoryError) as caught:
        catalog.read_html(hashlib.sha256(directory.name.encode()).hexdigest(), other)
    assert caught.value.status_code == 403
    viewer = Principal("viewer", ApplicationRole.ANALYST, ("001",))
    with pytest.raises(LocalRepositoryError) as caught:
        catalog.list(viewer)
    assert caught.value.status_code == 403
    with pytest.raises(LocalRepositoryError):
        catalog.read_html("../observed-test/report.html", ADMIN)


def test_duplicate_json_keys_rejected(tmp_path):
    from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog
    directory, _ = artifact(tmp_path)
    path = directory / "manifest.json"
    path.write_text(path.read_text().replace('"nonformal": true',
                                           '"nonformal": false, "nonformal": true'))
    assert ObservedReportCatalog(tmp_path).list(ADMIN) == ()


def test_forged_coverage_even_with_updated_hash_is_rejected(tmp_path):
    from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog
    directory, _ = artifact(tmp_path)
    model_path = directory / "observations.json"
    model = json.loads(model_path.read_bytes())
    model["authoritative_total"] = 42
    data = json.dumps(model).encode()
    model_path.write_bytes(data)
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["observations_sha256"] = hashlib.sha256(data).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    assert ObservedReportCatalog(tmp_path).list(ADMIN) == ()


def test_manifest_size_bound(tmp_path):
    from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog
    directory, _ = artifact(tmp_path)
    (directory / "manifest.json").write_bytes(b" " * (65536 + 1))
    assert ObservedReportCatalog(tmp_path).list(ADMIN) == ()


@pytest.mark.parametrize("marker", [None, "cardbi.observed-report-reviewed.v0"])
def test_unreviewed_manifest_is_not_disclosed(tmp_path, marker):
    from cardbi.local_validation.dashboard.observed_catalog import ObservedReportCatalog
    directory, _ = artifact(tmp_path)
    path = directory / "manifest.json"
    manifest = json.loads(path.read_bytes())
    if marker is None:
        manifest.pop("review_contract")
    else:
        manifest["review_contract"] = marker
    path.write_text(json.dumps(manifest))
    catalog = ObservedReportCatalog(tmp_path)
    assert catalog.list(ADMIN) == ()
    with pytest.raises(LocalRepositoryError) as caught:
        catalog.read_html(hashlib.sha256(directory.name.encode()).hexdigest(), ADMIN)
    assert caught.value.status_code == 404


def test_unreviewed_manifest_skips_large_artifact_reads(tmp_path, monkeypatch):
    from cardbi.local_validation.dashboard import observed_catalog as module
    directory, _ = artifact(tmp_path)
    path = directory / "manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest.pop("review_contract")
    path.write_text(json.dumps(manifest))
    original = module._read

    def read(path, maximum):
        assert path.name == "manifest.json", "unreviewed artifact payload must not be read"
        return original(path, maximum)

    monkeypatch.setattr(module, "_read", read)
    assert module.ObservedReportCatalog(tmp_path).list(ADMIN) == ()


def test_reparse_attribute_rejected(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from cardbi.local_validation.dashboard import observed_catalog as module
    original = module.Path.lstat
    directory, _ = artifact(tmp_path)

    def lstat(path):
        info = original(path)
        if path == directory:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info

    monkeypatch.setattr(module.Path, "lstat", lstat)
    assert module.ObservedReportCatalog(tmp_path).list(ADMIN) == ()
