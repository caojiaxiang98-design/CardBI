"""Persistence and restart behavior of the API-hosted collection queue."""
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from cardbi.collection.app import build_app, create_app
from cardbi.collection.repository import Queue, metadata
from cardbi.collection.runtime import summarize


def test_queue_survives_restart_and_quarantines_interrupted_unit():
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    params = {"profile": "overseas_card_transactions", "scope": {"payment_channel_id": "1389"},
              "start_date": "2026-10-29", "end_date": "2026-10-29", "max_source_rows": 1000}
    queue = Queue(engine)
    job = queue.create(date(2026, 10, 29), date(2026, 10, 29), "config-sha", [params, params])
    assert queue.claim()["status"] == "count"
    restarted = Queue(engine)
    restarted.recover()
    assert [item["status"] for item in restarted.get(job)["units"]] == ["needs_review", "queued"]
    assert restarted.claim() is None


def test_requeueing_same_range_preserves_previous_attempt():
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    queue = Queue(engine)
    day = date(2026, 10, 29)
    params = {"profile": "fraud_events", "scope": {}, "start_date": str(day), "end_date": str(day),
              "max_source_rows": 100}
    job = queue.create(day, day, "config-sha", [params])
    unit = queue.claim()
    queue.finish(unit["id"], "failed", {"error": "source_failed"})
    retry = queue.retry(job, [unit["id"]], False)
    assert retry != job
    assert queue.get(job)["units"][0]["status"] == "failed"
    assert queue.claim()["job_id"] == retry


def test_local_job_progress_is_persisted_without_token(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    metadata.create_all(engine)
    config = Path("docs/operations/report-source-collection-config.json")
    queue = Queue(engine)
    app = build_app(queue, config, None)
    with TestClient(app) as client:
        assert client.get("/api/collection/sources").status_code == 200
        assert client.get("/api/collection/jobs").status_code == 200
        create = client.post("/api/collection/jobs", json={
            "start_date": "2026-10-29", "end_date": "2026-10-29",
            "profiles": ["overseas_card_transactions"], "payment_channel_id": "1389",
        })
        assert create.status_code == 202
        key = create.json()["job_id"]
        item = queue.claim()
        queue.finish(item["id"], "export")
        view = client.get(f"/api/collection/jobs/{key}").json()
        assert view["progress"]["running"] == 1
        assert view["units"][0]["status"] == "export"
        queue.finish(item["id"], "completed", {"days": [{"existing_rows": 599, "inserted_rows": 0}]})
        view = client.get(f"/api/collection/jobs/{key}").json()
        assert view["progress"]["completed"] == 1
        assert view["units"][0]["result"]["days"][0]["existing_rows"] == 599
        assert client.post("/api/reports", json={
            "start_date": "2026-10-22", "end_date": "2026-10-29",
        }).status_code == 503
        assert client.get("/api/reports/example").status_code == 503
        assert client.post(f"/api/collection/jobs/{key}/retry", json={
            "unit_ids": [item["id"]],
        }).status_code == 409


def test_local_factory_does_not_require_api_token(monkeypatch):
    monkeypatch.delenv("CARDBI_COLLECTION_API_TOKEN", raising=False)
    dsn = "mysql+pymysql://test:test@127.0.0.1/cardbi_test"
    monkeypatch.setenv("CARDBI_COLLECTION_DATABASE_URL", dsn)
    monkeypatch.setenv("CARDBI_SCOPED_INGESTION_DSN", dsn)
    monkeypatch.setenv("CARDBI_REPORT_DATABASE_URL", dsn)
    assert "securitySchemes" not in create_app().openapi().get("components", {})


def test_uncertain_upstream_timeout_preserves_verified_days():
    result = (
        '{"status":"committed","day":"2026-10-29","database_rows":3,"unknown":"hidden"}\n'
        '{"status":"failed","stage":"export","detail":"smartbiaic exited with code 4"}'
    )
    state, evidence = summarize(result, 1)
    assert state == "needs_review"
    assert evidence["days"] == [{"status": "committed", "day": "2026-10-29", "database_rows": 3}]
