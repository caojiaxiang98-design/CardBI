"""Formal boundaries reject local input before touching infrastructure."""

from dataclasses import replace
from hashlib import sha256
from typing import cast

import pytest
from sqlalchemy import Engine

from cardbi.contracts.report_input import (
    BuildMode,
    ReportInputManifest,
    SnapshotContractError,
    canonical_manifest,
)
from cardbi.contracts.report_ports import (
    FixedInputReader,
    QualificationReader,
    SnapshotBuildRepository,
)
from cardbi.reporting.build_pipeline import TrustedReportBuilder
from cardbi.reporting.snapshot_repository import MySqlSnapshotBuildRepository
from tests.helpers.report_snapshots import manifest, request


class NoEffects:
    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"unexpected infrastructure access: {name}")


def local_manifest() -> ReportInputManifest:
    provisional = replace(
        manifest(), mode=BuildMode.LOCAL_NONFORMAL, contract_version="cardbi.local-report-input.v1"
    )
    return replace(provisional, manifest_sha256=sha256(canonical_manifest(provisional)).hexdigest())


@pytest.mark.parametrize("allow_synthetic", [False, True])
def test_formal_builder_rejects_local_even_with_allow_synthetic(allow_synthetic: bool) -> None:
    forbidden = NoEffects()
    builder = TrustedReportBuilder(
        cast(FixedInputReader, forbidden),
        cast(QualificationReader, forbidden),
        cast(SnapshotBuildRepository, forbidden),
        allow_synthetic=allow_synthetic,
    )
    with pytest.raises(SnapshotContractError, match="UNQUALIFIED_INPUT"):
        builder.build(local_manifest(), request())


@pytest.mark.parametrize("allow_synthetic", [False, True])
def test_formal_repository_rejects_local_before_db(allow_synthetic: bool) -> None:
    repository = MySqlSnapshotBuildRepository.__new__(MySqlSnapshotBuildRepository)
    repository._engine = cast(Engine, NoEffects())
    repository._allow_synthetic = allow_synthetic
    with pytest.raises(SnapshotContractError, match="UNQUALIFIED_INPUT"):
        repository.begin(local_manifest(), request())


def test_formal_wire_contract_rejects_local_mode_and_envelope_version() -> None:
    with pytest.raises(SnapshotContractError):
        replace(manifest(), mode=BuildMode.LOCAL_NONFORMAL)
    with pytest.raises(SnapshotContractError):
        replace(manifest(), contract_version="cardbi.local-report-input.v1")
    assert local_manifest().contract_version == "cardbi.local-report-input.v1"


@pytest.mark.parametrize("mode", [BuildMode.SYNTHETIC, BuildMode.QUALIFIED])
def test_old_manifest_canonical_bytes_unchanged(mode: BuildMode) -> None:
    from datetime import UTC, datetime

    from cardbi.contracts.batch import BatchIdentity
    from cardbi.contracts.report_input import InputSelection, SourceTimeState

    value = ReportInputManifest(
        "cardbi.report-input.v1",
        mode,
        (
            InputSelection(
                BatchIdentity("synthetic", "0001", request().window.start),
                "a" * 64,
                "synthetic-run",
                "b" * 64,
                "c" * 64,
            ),
        ),
        (),
        datetime(2020, 1, 3, tzinfo=UTC),
        SourceTimeState.TIMEZONE_UNCONFIRMED,
        None,
        "synthetic-qualification" if mode is BuildMode.QUALIFIED else None,
        "0" * 64,
    )
    qualification = b'"synthetic-qualification"' if mode is BuildMode.QUALIFIED else b"null"
    expected = (
        b'{"confirmed_source_timezone":null,"contract_version":"cardbi.report-input.v1","cutoff_utc":"2020-01-03T00:00:00.000000Z","dependencies":[],"domain":"cardbi.report-input.v1","inputs":[{"accepted_content_sha256":"'
        + b"c" * 64
        + b'","batch_identity":{"business_date":"2020-01-01","institution_id":"0001","source_resource_id":"synthetic"},"input_version_id":"'
        + b"a" * 64
        + b'","raw_sha256":"'
        + b"b" * 64
        + b'","run_id":"synthetic-run"}],"mode":"'
        + mode.value.encode()
        + b'","qualification_id":'
        + qualification
        + b',"source_time_state":"timezone_unconfirmed"}'
    )
    assert canonical_manifest(value) == expected


def test_formal_schema_check_not_expanded() -> None:
    from sqlalchemy import CheckConstraint

    from cardbi.warehouse.schema import report_manifest

    checks = [
        str(check.sqltext)
        for check in report_manifest.constraints
        if isinstance(check, CheckConstraint) and "build_mode" in str(check.sqltext)
    ]
    assert checks == ["build_mode IN ('synthetic','qualified')"]
