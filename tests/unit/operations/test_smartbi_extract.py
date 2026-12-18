from datetime import UTC, date, datetime

from cardbi.connector import ExtractionResult, ExtractionStatus
from cardbi.operations.smartbi_extract import ExitCode, main


def test_managed_assembly_uses_existing_binding_inspection_and_v2(monkeypatch):
    from types import SimpleNamespace
    import cardbi.operations.smartbi_extract as module

    settings = SimpleNamespace(staging_root=object(), raw_root=object())
    database = SimpleNamespace(retry_count=0, retry_backoff_ms=0)
    binding, inspector, ledger, publisher = object(), object(), object(), object()
    captured = {}
    monkeypatch.setattr(module.SmartBiSettings, "from_env", lambda: settings)
    monkeypatch.setattr(module.DatabaseSettings, "from_env", lambda role: database)
    monkeypatch.setattr(module, "create_mysql_engine", lambda _: object())
    monkeypatch.setattr(module, "create_mysql_extraction_ledger", lambda *args, **kwargs: ledger)
    monkeypatch.setattr(module, "existing_profile", lambda value: binding)
    monkeypatch.setattr(module, "artifact_inspector", lambda value: inspector)
    monkeypatch.setattr(module, "RawPackagePublisher", lambda **kwargs: publisher)
    monkeypatch.setattr(
        module, "SmartBiCliExtractor", lambda **kwargs: captured.update(kwargs) or object()
    )
    monkeypatch.setenv("CARDBI_MAX_PACKAGE_BYTES", "10000")
    module._build_extractor(date(2026, 9, 23))
    assert captured["settings"] is settings
    assert captured["profile_binding"] is binding
    assert captured["artifact_inspector"] is inspector
    assert captured["ledger"] is ledger and captured["publisher"] is publisher
    assert "secret" not in captured and "credential_factory" not in captured


class _Extractor:
    def __init__(self, result: ExtractionResult) -> None:
        self.result = result
        self.request = None

    def extract(self, request):  # type: ignore[no-untyped-def]
        self.request = request
        return self.result

    def operational_events(self, request, result):  # type: ignore[no-untyped-def]
        return (
            {
                "event": "SMARTBI_EXTRACTION",
                "run_id": request.run_id,
                "state": "succeeded" if result.status is not ExtractionStatus.FAILED else "failed",
                **(
                    {"safe_error_code": result.safe_error_code}
                    if result.safe_error_code is not None
                    else {}
                ),
            },
            {"event": "SMARTBI_HEALTH", "run_id": request.run_id, "alert_codes": []},
        )


def _result(status: ExtractionStatus, code: str | None = None) -> ExtractionResult:
    now = datetime(2026, 8, 2, tzinfo=UTC)
    return ExtractionResult(
        status=status,
        package_directory=(
            "card_order2.v1/inst/2026-08-01/run" if status is ExtractionStatus.PACKAGED else None
        ),
        raw_row_count=1 if status is ExtractionStatus.PACKAGED else 0,
        started_at=now,
        finished_at=now,
        safe_error_code=code,
        attempts_used=1,
    )


def test_main_builds_exactly_one_closed_registry_unit(capsys) -> None:  # type: ignore[no-untyped-def]
    extractor = _Extractor(_result(ExtractionStatus.PACKAGED))

    code = main(
        [
            "--source-alias",
            "card_order2.v1",
            "--institution",
            "101590000109",
            "--business-date",
            "2026-08-01",
        ],
        extractor_factory=lambda _business_date: extractor,
    )

    assert code == ExitCode.OK
    assert extractor.request.batch_identity.business_date == date(2026, 8, 1)
    assert extractor.request.batch_identity.institution_id == "101590000109"
    assert extractor.request.source_parameters == {
        "source_alias": "card_order2.v1",
        "institution_id": "101590000109",
        "start_date": "2026-08-01",
        "end_date": "2026-08-01",
    }
    assert "SMARTBI_EXTRACTION" in capsys.readouterr().out


def test_main_rejects_raw_resource_id_without_constructing_extractor(capsys) -> None:  # type: ignore[no-untyped-def]
    code = main(
        [
            "--source-alias",
            "Iff80808101836a1f6a1fe2e5018383a6702c4dc0",
            "--institution",
            "101590000109",
            "--business-date",
            "2026-08-01",
        ],
        extractor_factory=lambda _date: (_ for _ in ()).throw(AssertionError("must not build")),
    )

    assert code == ExitCode.INVALID_ARGUMENT
    output = capsys.readouterr()
    assert "Iff808" not in output.out + output.err


def test_main_maps_safe_source_failure_without_leaking_exception(capsys) -> None:  # type: ignore[no-untyped-def]
    extractor = _Extractor(_result(ExtractionStatus.FAILED, "SMARTBI_TIMEOUT"))
    code = main(
        [
            "--source-alias",
            "card_order2.v1",
            "--institution",
            "inst",
            "--business-date",
            "2026-08-01",
        ],
        extractor_factory=lambda _date: extractor,
    )
    assert code == ExitCode.EXTRACTION_FAILED
    assert "SMARTBI_TIMEOUT" in capsys.readouterr().out


def test_main_returns_safe_configuration_error(capsys) -> None:  # type: ignore[no-untyped-def]
    def fail(_date):  # type: ignore[no-untyped-def]
        raise RuntimeError("p" + "assword=never-print-this")

    code = main(
        [
            "--source-alias",
            "card_order2.v1",
            "--institution",
            "inst",
            "--business-date",
            "2026-08-01",
        ],
        extractor_factory=fail,
    )
    assert code == ExitCode.CONFIGURATION_ERROR
    assert "never-print-this" not in capsys.readouterr().out


def test_main_fails_safely_when_authoritative_health_event_cannot_be_built(capsys) -> None:  # type: ignore[no-untyped-def]
    extractor = _Extractor(_result(ExtractionStatus.PACKAGED))
    extractor.operational_events = lambda *_args: (_ for _ in ()).throw(  # type: ignore[method-assign]
        RuntimeError("p" + "assword=never-print-health-path")
    )

    code = main(
        [
            "--source-alias",
            "card_order2.v1",
            "--institution",
            "inst",
            "--business-date",
            "2026-08-01",
        ],
        extractor_factory=lambda _date: extractor,
    )

    assert code == ExitCode.INTERNAL_ERROR
    output = capsys.readouterr().out
    assert "OPERATIONAL_EVENT_UNAVAILABLE" in output
    assert "never-print" not in output
