"""Personal, nonformal bounded observations with no managed effect dependencies."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
import json
import re
from pathlib import Path
import tempfile

from cardbi.connector.models import ExtractionRequest
from cardbi.connector.smartbi.artifact import SmartBiArtifactInspector
from cardbi.connector.smartbi.capability import SmartBiProfileMode, load_capability_profile
from cardbi.connector.smartbi.command import (
    build_card_order2_probe_command,
    resolve_source_resource_id,
)
from cardbi.connector.smartbi.encoding import canonicalize_smartbi_csv, CsvConversionError
from cardbi.connector.smartbi.native_result import normalize_probe_result
from cardbi.connector.smartbi.output import reserve_output, OutputIdentityError
from cardbi.connector.smartbi.profile import ExistingCliProfileBinding
from cardbi.connector.smartbi.result import SafeExtractionFailure
from cardbi.connector.smartbi.runner import SmartBiProcessRunner
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.contracts.card_order2 import CARD_ORDER2_COLUMNS


@dataclass(frozen=True, slots=True)
class SmartBiProbeSummary:
    state: str
    returned_rows: int
    total_rows: int
    schema_status: str
    encoding_status: str
    artifact_sha256: str | None
    capability_sha256: str | None
    safe_error_code: str | None
    effect_class: str = field(default="nonformal_probe", init=False)

    def __post_init__(self) -> None:
        if (
            self.state not in {"validated", "failed"}
            or self.schema_status not in {"valid", "unavailable"}
            or self.encoding_status not in {"utf-8", "utf-8-sig", "gb18030", "unavailable"}
            or type(self.returned_rows) is not int
            or type(self.total_rows) is not int
            or not 0 <= self.returned_rows <= self.total_rows <= 9_223_372_036_854_775_807
        ):
            raise ValueError("SMARTBI_PROBE_SUMMARY_INVALID")
        for digest in (self.artifact_sha256, self.capability_sha256):
            if digest is not None and (
                type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            ):
                raise ValueError("SMARTBI_PROBE_SUMMARY_INVALID")
        if self.safe_error_code is not None and (
            type(self.safe_error_code) is not str
            or re.fullmatch(r"SMARTBI_[A-Z_]{1,64}", self.safe_error_code) is None
        ):
            raise ValueError("SMARTBI_PROBE_SUMMARY_INVALID")
        if self.state == "validated" and (
            self.safe_error_code is not None
            or self.schema_status != "valid"
            or self.encoding_status == "unavailable"
            or self.artifact_sha256 is None
            or self.capability_sha256 is None
        ):
            raise ValueError("SMARTBI_PROBE_SUMMARY_INVALID")
        if self.state == "failed" and (
            self.safe_error_code is None
            or self.returned_rows != 0
            or self.total_rows != 0
            or self.schema_status != "unavailable"
            or self.encoding_status != "unavailable"
        ):
            raise ValueError("SMARTBI_PROBE_SUMMARY_INVALID")

    def canonical_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def validate_probe_request(request: ExtractionRequest, *, limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("SMARTBI_PROBE_LIMIT_INVALID")
    batch = request.batch_identity
    if date(2026, 8, 1) <= batch.business_date <= date(2026, 8, 7):
        raise ValueError("SMARTBI_PROBE_FROZEN_PERIOD")
    if request.attempt != 1 or batch.source_resource_id != resolve_source_resource_id(
        "card_order2.v1"
    ):
        raise ValueError("SMARTBI_PROBE_ARGUMENT_INVALID")
    day = batch.business_date.isoformat()
    if dict(request.source_parameters) != {
        "source_alias": "card_order2.v1",
        "institution_id": batch.institution_id,
        "start_date": day,
        "end_date": day,
    }:
        raise ValueError("SMARTBI_PROBE_ARGUMENT_INVALID")


class SmartBiCliProbe:
    def __init__(
        self,
        *,
        settings: SmartBiSettings,
        profile_binding: ExistingCliProfileBinding,
        artifact_inspector: SmartBiArtifactInspector,
        clock: Callable[[], datetime],
        cancellation_requested: Callable[[], bool] = lambda: False,
        runner_factory: Callable[[ExistingCliProfileBinding], SmartBiProcessRunner] | None = None,
    ) -> None:
        if (
            settings.profile_mode is not SmartBiProfileMode.PERSONAL_NONFORMAL
            or profile_binding.mode is not SmartBiProfileMode.PERSONAL_NONFORMAL
        ):
            raise ValueError("SMARTBI_PROBE_MODE_INVALID")
        if (
            settings.account_key != profile_binding.account_key
            or settings.profile_root != profile_binding.profile_root
        ):
            raise ValueError("SMARTBI_PROBE_BINDING_INVALID")
        self._settings = settings
        self._binding = profile_binding
        self._inspector = artifact_inspector
        self._clock = clock
        self._cancelled = cancellation_requested
        self._runner = runner_factory or (
            lambda binding: SmartBiProcessRunner(
                profile_binding=binding,
                executable=settings.executable,
                executable_sha256=settings.executable_sha256,
                cancellation_requested=cancellation_requested,
            )
        )

    def probe(self, request: ExtractionRequest, *, limit: int) -> SmartBiProbeSummary:
        validate_probe_request(request, limit=limit)
        artifact = None
        capability = None

        def failure(code: str) -> SmartBiProbeSummary:
            return SmartBiProbeSummary(
                "failed",
                0,
                0,
                "unavailable",
                "unavailable",
                artifact.executable_sha256 if artifact else None,
                capability.sha256 if capability else None,
                code,
            )

        try:
            capability = load_capability_profile(
                self._settings.capability_profile_path, self._settings.capability_profile_sha256
            )
            artifact = self._inspector.inspect()
            if (
                artifact.executable_sha256 != self._settings.executable_sha256
                or artifact.capability_profile_sha256 != capability.sha256
                or artifact.capability_profile_id != capability.profile_id
            ):
                return failure("SMARTBI_PROBE_BINDING_INVALID")
            if self._cancelled():
                return failure("SMARTBI_CANCELLED")
            self._settings.staging_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Local safe intent exists before launch and has no durable/formal identity.
            self._intent = {
                "effectClass": "nonformal_probe",
                "limit": limit,
                "artifact_sha256": artifact.executable_sha256,
                "capability_sha256": capability.sha256,
            }
            with (
                tempfile.TemporaryDirectory(
                    prefix="probe-", dir=self._settings.staging_root
                ) as directory,
                ExitStack() as outputs,
            ):
                workspace = Path(directory)
                output = workspace / "source.csv"
                with self._binding.hold():
                    command = build_card_order2_probe_command(
                        request, self._settings, output, self._binding, limit=limit
                    )
                    reserved = outputs.enter_context(reserve_output(output))
                    process = self._runner(self._binding).run(
                        command, float(self._settings.timeout_seconds)
                    )
                    reserved.assert_identity()
                    parsed = normalize_probe_result(
                        process,
                        request.batch_identity,
                        output,
                        limit=limit,
                        artifact=artifact,
                        tool_expires_at=self._settings.tool_expires_at,
                        credential_expires_at=self._settings.credential_expires_at,
                        result_contract=capability.result_contract,
                        now=self._clock(),
                    )
                    if isinstance(parsed, SafeExtractionFailure):
                        return failure(parsed.code)
                    if self._cancelled():
                        return failure("SMARTBI_CANCELLED")
                    with canonicalize_smartbi_csv(
                        output,
                        CARD_ORDER2_COLUMNS,
                        parsed.returned_rows,
                        private_candidate_root=workspace,
                        reserved_output=reserved,
                    ) as evidence:
                        evidence.validate_source_unit(request.batch_identity)
                        if self._cancelled():
                            return failure("SMARTBI_CANCELLED")
                        return SmartBiProbeSummary(
                            "validated",
                            parsed.returned_rows,
                            parsed.total_rows,
                            "valid",
                            evidence.source_encoding,
                            artifact.executable_sha256,
                            capability.sha256,
                            None,
                        )
        except KeyboardInterrupt, SystemExit, GeneratorExit:
            raise
        except OutputIdentityError:
            return failure("SMARTBI_OUTPUT_IDENTITY_MISMATCH")
        except CsvConversionError as error:
            if error.code.value == "SMARTBI_OUTPUT_IDENTITY_MISMATCH":
                return failure("SMARTBI_OUTPUT_IDENTITY_MISMATCH")
            return failure("SMARTBI_PROBE_CSV_INVALID")
        except Exception:
            return failure("SMARTBI_PROBE_VALIDATION_FAILED")
