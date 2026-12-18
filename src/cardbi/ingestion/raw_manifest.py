"""Strict models for the RAW Package Contract v1 manifest."""

from datetime import date, datetime, timedelta
import json
import unicodedata
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from cardbi.contracts.batch import BatchIdentity as BatchIdentity

NonEmptyString = Annotated[str, StringConstraints(min_length=1)]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
NonNegativeInteger = Annotated[int, Field(strict=True, ge=0)]
PositiveInteger = Annotated[int, Field(strict=True, gt=0)]


class _SourceEvidenceCommon(BaseModel):
    """Strict producer metadata for the retained original SmartBI export."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file: Literal["source-export.csv"]
    digest_file: Literal["source-export.csv.sha256"]
    file_size: NonNegativeInteger
    sha256: Sha256Hex
    retention: Literal["raw-package"]

    @field_validator("schema_version", mode="before", check_fields=False)
    @classmethod
    def exact_schema_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema version must be an exact integer")
        return value


class SourceEvidenceV1(_SourceEvidenceCommon):
    """Historical GB18030 sidecar, unchanged on disk."""

    schema_version: Literal[1]
    encoding: Literal["gb18030"]


class SourceEvidenceV2(_SourceEvidenceCommon):
    """Frozen original-byte and approved artifact/capability bindings."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[2]
    encoding: Literal["utf-8", "utf-8-sig", "gb18030"]
    encoding_contract: Literal["exact-card-order2-header-detect-v1"]
    executable_sha256: Sha256Hex
    reported_version: str
    capability_profile_id: Literal["smartbi-native-query-v1"]
    capability_profile_sha256: Sha256Hex

    @field_validator("reported_version")
    @classmethod
    def bounded_version(cls, value: str) -> str:
        if (
            not value
            or value != value.strip()
            or len(value.encode("utf-8")) > 256
            or any(
                unicodedata.category(char).startswith("C")
                or unicodedata.category(char) in {"Zl", "Zp"}
                for char in value
            )
        ):
            raise ValueError("invalid reported version")
        return value


SourceEvidence = SourceEvidenceV1 | SourceEvidenceV2


def parse_source_evidence(data: bytes) -> SourceEvidence:
    """Closed schema dispatch, with no JSON key ambiguity or version coercion."""

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate source evidence field")
            result[key] = value
        return result

    payload = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    if type(payload) is not dict or type(payload.get("schema_version")) is not int:
        raise ValueError("invalid source evidence schema")
    if payload["schema_version"] == 1:
        return SourceEvidenceV1.model_validate(payload)
    if payload["schema_version"] == 2:
        return SourceEvidenceV2.model_validate(payload)
    raise ValueError("unsupported source evidence schema")


class RawManifestV1(BaseModel):
    """Validated immutable representation of a v1 RAW package manifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contract_version: Literal[1]
    run_id: NonEmptyString
    source_resource_id: NonEmptyString
    source_name: NonEmptyString
    institution_id: NonEmptyString
    business_date: date
    extractor_type: NonEmptyString
    extractor_version: NonEmptyString
    source_tool_version: NonEmptyString
    started_at: datetime
    finished_at: datetime
    raw_row_count: NonNegativeInteger
    data_file: Literal["data.csv"]
    data_file_size: NonNegativeInteger
    data_file_sha256: Sha256Hex
    columns: tuple[NonEmptyString, ...] = Field(min_length=1)
    status: Literal["success", "zero_rows"]
    safe_error_code: str | None
    attempt: PositiveInteger
    source_node_id: NonEmptyString
    classification: NonEmptyString

    @field_validator("started_at", "finished_at")
    @classmethod
    def timestamps_must_be_utc(cls, value: datetime) -> datetime:
        """Reject naive timestamps and non-UTC offsets."""
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("timestamp must be UTC-aware")
        return value

    @field_validator("columns")
    @classmethod
    def columns_must_be_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Reject ambiguous manifests with duplicate column names."""
        if len(value) != len(set(value)):
            raise ValueError("columns must be unique")
        return value

    @model_validator(mode="after")
    def finish_must_not_precede_start(self) -> Self:
        """Reject impossible extraction intervals."""
        if self.finished_at < self.started_at:
            raise ValueError("finished_at must not be earlier than started_at")
        return self

    @model_validator(mode="after")
    def status_must_match_row_count(self) -> Self:
        """Keep extraction status consistent with the observed source row count."""
        if self.status == "success" and self.raw_row_count == 0:
            raise ValueError("success requires raw_row_count greater than zero")
        if self.status == "zero_rows" and self.raw_row_count != 0:
            raise ValueError("zero_rows requires raw_row_count equal to zero")
        return self

    @property
    def batch_identity(self) -> BatchIdentity:
        """Return the immutable logical identity of this source batch."""
        return BatchIdentity(
            source_resource_id=self.source_resource_id,
            institution_id=self.institution_id,
            business_date=self.business_date,
        )
