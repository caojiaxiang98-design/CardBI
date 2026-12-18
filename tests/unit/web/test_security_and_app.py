"""Role, scope, signed identity and fail-closed HTTP application tests."""

from datetime import UTC, datetime
import hashlib
import hmac
from pathlib import Path

from fastapi import Request
from fastapi.testclient import TestClient

from cardbi.contracts.access import ApplicationRole, Principal
from cardbi.contracts.report_models import CardGroupPage, DetailPage
from cardbi.exporting.queue import FileExportQueue
from cardbi.exporting.worker import ExportWorker
from cardbi.web.app import create_app
from cardbi.web.security import HmacHeaderIdentityResolver
from tests.helpers.published_report import synthetic_published_report


SYNTHETIC_CREDENTIAL = b"synthetic-signing-secret-is-at-least-32-bytes"
SYNTHETIC_CREDENTIAL_2 = b"synthetic-signing-secret-is-at-least-32-bytes"


class Publications:
    def __init__(self):
        self.report = synthetic_published_report()

    def resolve(self, report_id: str, snapshot_id: str | None = None):
        assert report_id == self.report.snapshot.identity.report_id  # type: ignore[union-attr]
        if snapshot_id is not None:
            assert snapshot_id == self.report.snapshot.identity.snapshot_id  # type: ignore[union-attr]
        return self.report


class Details:
    def __init__(self):
        self.queries = []

    def details(self, snapshot_id, scope, query):
        self.queries.append(query)
        return DetailPage(snapshot_id, scope, query, (), None)

    def card_groups(self, snapshot_id, scope, query):
        self.queries.append(query)
        return CardGroupPage(snapshot_id, scope, query, (), None)


def _request(headers: dict[str, str], *, path: str = "/") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
            "client": ("127.0.0.1", 12345),
            "server": ("cardbi.test", 443),
        }
    )


def test_hmac_identity_accepts_exact_canonical_request_and_rejects_tampering() -> None:
    secret = SYNTHETIC_CREDENTIAL
    timestamp = str(int(datetime.now(UTC).timestamp()))
    canonical = "\n".join((timestamp, "actor-1", "analyst", "000109", "GET", "/report"))
    signature = hmac.new(secret, canonical.encode(), hashlib.sha256).hexdigest()
    headers = {
        "x-cardbi-actor": "actor-1",
        "x-cardbi-role": "analyst",
        "x-cardbi-institutions": "000109",
        "x-cardbi-timestamp": timestamp,
        "x-cardbi-signature": signature,
    }
    resolver = HmacHeaderIdentityResolver(secret, maximum_age_seconds=60)
    assert resolver(_request(headers, path="/report")) == Principal(
        "actor-1", ApplicationRole.ANALYST, ("000109",)
    )
    assert resolver(_request(headers, path="/reports")) is None


def test_roles_security_headers_and_snapshot_metadata(tmp_path: Path) -> None:
    publications = Publications()
    details = Details()
    leadership = Principal("leader", ApplicationRole.LEADERSHIP_VIEWER, ("000109",))
    app = create_app(
        publications,
        details,
        default_report_id="report-one",
        identity_resolver=lambda _request: leadership,
    )
    client = TestClient(app)
    overview = client.get("/")
    assert overview.status_code == 200
    assert "统计截止" not in overview.text
    assert overview.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in overview.headers["content-security-policy"]
    assert client.get("/observations").status_code == 403
    assert client.get("/reports").status_code == 403
    api = client.get("/api/v1/reports/report-one")
    assert api.status_code == 200
    assert api.json()["model"]["cutoff_utc"].endswith("Z")
    assert client.get("/api/v1/reports/report-one/transactions").status_code == 403

    administrator = Principal("admin", ApplicationRole.ADMINISTRATOR, ("000109",))
    export_queue = FileExportQueue(
        (tmp_path / "exports").resolve(),
        maximum_pending_jobs=2,
        retention_seconds=60,
        maximum_output_bytes=1_000_000,
        running_timeout_seconds=60,
    )
    admin_app = create_app(
        publications,
        details,
        default_report_id="report-one",
        identity_resolver=lambda _request: administrator,
        export_queue=export_queue,
    )
    admin = TestClient(admin_app)
    center = admin.get("/reports")
    assert center.status_code == 200 and "统计截止" in center.text
    queued = admin.post(
        "/api/v1/reports/report-one/exports?format=csv",
        headers={"X-CardBI-Export-Intent": "1"},
    )
    assert queued.status_code == 200
    assert admin.get("/api/v1/reports/report-one/transactions").status_code == 200
    assert admin.get("/api/v1/reports/report-one/card-groups").status_code == 200
    expected_filters = publications.report.snapshot.model.request.filters  # type: ignore[union-attr]
    assert details.queries[-2].filters == expected_filters
    assert details.queries[-1].filters == expected_filters
    job_id = queued.json()["job_id"]
    assert admin.get(f"/api/v1/exports/{job_id}").status_code == 200

    reduced_scope_app = create_app(
        publications,
        details,
        default_report_id="report-one",
        identity_resolver=lambda _request: Principal(
            "admin", ApplicationRole.ADMINISTRATOR, ("different-institution",)
        ),
        export_queue=export_queue,
    )
    assert TestClient(reduced_scope_app).get(f"/api/v1/exports/{job_id}").status_code == 404


def test_missing_identity_fails_closed() -> None:
    app = create_app(Publications(), Details(), default_report_id="report-one")
    response = TestClient(app).get("/")
    assert response.status_code == 403


def _signed_headers(
    secret: bytes,
    method: str,
    path: str,
    *,
    actor: str = "signed-admin",
    institutions: str = "000109",
) -> dict[str, str]:
    timestamp = str(int(datetime.now(UTC).timestamp()))
    canonical = "\n".join((timestamp, actor, "administrator", institutions, method.upper(), path))
    signature = hmac.new(secret, canonical.encode(), hashlib.sha256).hexdigest()
    return {
        "x-cardbi-actor": actor,
        "x-cardbi-role": "administrator",
        "x-cardbi-institutions": institutions,
        "x-cardbi-timestamp": timestamp,
        "x-cardbi-signature": signature,
    }


def test_signed_request_runs_worker_and_downloads_digest_checked_export(tmp_path: Path) -> None:
    secret = SYNTHETIC_CREDENTIAL_2
    publications = Publications()
    jobs = FileExportQueue(
        (tmp_path / "exports").resolve(),
        maximum_pending_jobs=2,
        retention_seconds=60,
        maximum_output_bytes=1_000_000,
        running_timeout_seconds=60,
    )
    app = create_app(
        publications,
        Details(),
        default_report_id="report-one",
        identity_resolver=HmacHeaderIdentityResolver(secret, maximum_age_seconds=60),
        export_queue=jobs,
    )
    client = TestClient(app)
    request_path = "/api/v1/reports/report-one/exports"
    queued = client.post(
        request_path + "?format=csv",
        headers={
            **_signed_headers(secret, "POST", request_path),
            "X-CardBI-Export-Intent": "1",
        },
    )
    assert queued.status_code == 200
    assert ExportWorker(jobs, publications, maximum_rows=10_000, pdf_font_path=None).run_once()
    job_id = queued.json()["job_id"]
    download_path = f"/api/v1/exports/{job_id}/download"
    downloaded = client.get(download_path, headers=_signed_headers(secret, "GET", download_path))
    assert downloaded.status_code == 200
    assert downloaded.content.startswith(b"\xef\xbb\xbf")

    job = jobs.get(job_id)
    assert job is not None
    jobs.output_path(job).write_bytes(b"tampered")
    assert (
        client.get(download_path, headers=_signed_headers(secret, "GET", download_path)).status_code
        == 409
    )
