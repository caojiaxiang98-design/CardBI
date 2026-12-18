"""Pure, redacted P0 capability evidence; no Round 4 business calculations."""

from dataclasses import dataclass, replace
from enum import StrEnum
import json
import re
from typing import TYPE_CHECKING

from cardbi.p0.contract import P0CampaignManifest
from cardbi.p0.binding import P0CapabilityBinding

if TYPE_CHECKING:
    from cardbi.p0.readiness import P0ReadinessReport
    from cardbi.p0.repository import P0CampaignEvidence


class CapabilityState(StrEnum):
    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class SourceEffect(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    ATTEMPTED = "attempted"
    FAILED = "failed"
    UNKNOWN = "unknown"


class RawState(StrEnum):
    ABSENT = "absent"
    COMPLETE = "complete"
    FAILED = "failed"
    UNKNOWN = "unknown"


class InputState(StrEnum):
    ABSENT = "absent"
    COMMITTED = "committed"
    FAILED = "failed"
    UNKNOWN = "unknown"


class CampaignState(StrEnum):
    OPEN = "open"
    HALTED = "halted"
    COMPLETE = "complete"
    UNKNOWN = "unknown"


class DiscrepancyReason(StrEnum):
    SOURCE_CHANGE = "source_change"
    PARAMETER_MISMATCH = "parameter_mismatch"
    SCHEMA_CHANGE = "schema_change"
    CANDIDATE_KEY_FAILURE = "candidate_key_failure"
    SAME_KEY_CONTENT_CHANGE = "same_key_content_change"
    INCOMPLETE_EXTRACTION = "incomplete_extraction"


def display_state(
    source_effect: SourceEffect,
    raw_state: RawState,
    input_state: InputState,
    campaign_state: CampaignState,
) -> str:
    """Committed > complete RAW > failed > attempted > unknown > unattempted.

    Campaign halt remains a separate axis; input failure cannot erase RAW and
    an unknown downstream stage cannot erase an authoritative source failure.
    """
    if input_state is InputState.COMMITTED:
        return "input_committed"
    if raw_state is RawState.COMPLETE:
        return "raw_complete"
    if (
        source_effect is SourceEffect.FAILED
        or raw_state is RawState.FAILED
        or input_state is InputState.FAILED
    ):
        return "failed"
    if source_effect is SourceEffect.ATTEMPTED:
        return "source_attempted"
    if (
        source_effect is SourceEffect.UNKNOWN
        or raw_state is RawState.UNKNOWN
        or input_state is InputState.UNKNOWN
        or campaign_state is CampaignState.UNKNOWN
    ):
        return "unresolved"
    return "not_attempted"


@dataclass(frozen=True, slots=True)
class P0Counts:
    """Extraction and input quality counts, never transaction KPIs."""

    cli_row_count: int | None = None
    cli_total_rows: int | None = None
    parsed_count: int | None = None
    raw_count: int | None = None
    accepted_count: int | None = None
    duplicate_count: int | None = None
    conflict_count: int | None = None
    quarantined_count: int | None = None

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1):
                raise ValueError("p0.invalid_counts")

    def mapping(self) -> dict[str, int | None]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


@dataclass(frozen=True, slots=True)
class P0UnitReport:
    """Only closed states, counts and validated identities cross this boundary."""

    ordinal: int
    source_effect: SourceEffect
    raw_state: RawState
    input_state: InputState
    campaign_state: CampaignState
    counts: P0Counts = P0Counts()
    raw_identity: str | None = None
    input_identity: str | None = None
    run_identity: str | None = None
    cli_artifact_sha256: str | None = None
    cli_version: str | None = None
    discrepancies: tuple[DiscrepancyReason, ...] = ()
    formal_launch_consumed: bool | None = None
    source_attempt_count: int | None = None
    contained_child_launch_count: int | None = None
    managed_binding: P0CapabilityBinding | None = None

    def __post_init__(self) -> None:
        if type(self.ordinal) is not int or not 1 <= self.ordinal <= 14:
            raise ValueError("p0.invalid_ordinal")
        for evidence_value, evidence_type in (
            (self.source_effect, SourceEffect),
            (self.raw_state, RawState),
            (self.input_state, InputState),
            (self.campaign_state, CampaignState),
            (self.counts, P0Counts),
        ):
            if type(evidence_value) is not evidence_type:
                raise TypeError("p0.invalid_evidence_type")
        for identity_value in (
            self.raw_identity,
            self.input_identity,
            self.run_identity,
            self.cli_artifact_sha256,
        ):
            if identity_value is not None and (
                type(identity_value) is not str
                or re.fullmatch(r"[a-f0-9]{64}", identity_value) is None
            ):
                raise ValueError("p0.invalid_identity")
        if self.cli_version is not None and (
            type(self.cli_version) is not str
            or not 1 <= len(self.cli_version) <= 64
            or any(ord(c) < 32 or ord(c) == 127 for c in self.cli_version)
        ):
            raise ValueError("p0.invalid_tool_version")
        if (
            self.managed_binding is not None
            and type(self.managed_binding) is not P0CapabilityBinding
        ):
            raise ValueError("p0.invalid_managed_binding")
        if type(self.discrepancies) is not tuple or any(
            type(x) is not DiscrepancyReason for x in self.discrepancies
        ):
            raise ValueError("p0.invalid_discrepancy")
        if (
            self.formal_launch_consumed is not None
            and type(self.formal_launch_consumed) is not bool
        ):
            raise ValueError("p0.invalid_launch_evidence")
        for count_value in (self.source_attempt_count, self.contained_child_launch_count):
            if count_value is not None and (
                type(count_value) is not int or count_value not in {0, 1}
            ):
                raise ValueError("p0.invalid_launch_evidence")
        if (
            self.source_attempt_count is not None
            and self.contained_child_launch_count is not None
            and self.contained_child_launch_count > self.source_attempt_count
        ):
            raise ValueError("p0.invalid_launch_evidence")
        if self.formal_launch_consumed is False and any(
            value not in {None, 0}
            for value in (self.source_attempt_count, self.contained_child_launch_count)
        ):
            raise ValueError("p0.invalid_launch_evidence")
        if (
            self.formal_launch_consumed is False
            and self.source_effect is not SourceEffect.NOT_ATTEMPTED
        ):
            raise ValueError("p0.invalid_launch_evidence")
        if self.formal_launch_consumed is True and (
            self.source_effect is SourceEffect.NOT_ATTEMPTED
            or self.source_attempt_count not in {None, 1}
        ):
            raise ValueError("p0.invalid_launch_evidence")
        if self.input_state is InputState.COMMITTED and self.raw_state is not RawState.COMPLETE:
            raise ValueError("p0.input_without_raw")
        if self.raw_state is RawState.COMPLETE and self.source_effect is SourceEffect.NOT_ATTEMPTED:
            raise ValueError("p0.raw_without_source_effect")
        if self.source_effect is SourceEffect.NOT_ATTEMPTED and any(
            value is not None
            for value in (self.raw_identity, self.input_identity, self.run_identity)
        ):
            raise ValueError("p0.identity_without_source_effect")
        values = (
            self.counts.accepted_count,
            self.counts.duplicate_count,
            self.counts.conflict_count,
            self.counts.quarantined_count,
        )
        if self.counts.parsed_count is not None and all(v is not None for v in values):
            if sum(v for v in values if v is not None) != self.counts.parsed_count:
                raise ValueError("p0.unreconciled_input_counts")

    @property
    def display_state(self) -> str:
        return display_state(
            self.source_effect, self.raw_state, self.input_state, self.campaign_state
        )


def _count_value(value: int | None, state: CapabilityState) -> dict[str, object]:
    return {
        "state": CapabilityState.AVAILABLE.value if value is not None else state.value,
        "value": value,
    }


@dataclass(frozen=True, slots=True)
class P0CapabilityReport:
    manifest: P0CampaignManifest
    units: tuple[P0UnitReport, ...]
    capability_state: CapabilityState
    campaign_state: CampaignState

    def __post_init__(self) -> None:
        self.manifest.verify_integrity()
        if len(self.units) != 14 or tuple(u.ordinal for u in self.units) != tuple(range(1, 15)):
            raise ValueError("p0.invalid_report_scope")

    def mapping(self) -> dict[str, object]:
        missing = (
            CapabilityState.UNAVAILABLE
            if self.capability_state is CapabilityState.UNAVAILABLE
            else CapabilityState.UNKNOWN
        )
        rows: list[dict[str, object]] = []
        for unit, scope in zip(self.units, self.manifest.units, strict=True):
            rows.append(
                {
                    "ordinal": unit.ordinal,
                    "source_alias": scope.source_alias,
                    "institution_id": scope.batch_identity.institution_id,
                    "business_date": scope.batch_identity.business_date.isoformat(),
                    "source_effect": unit.source_effect.value,
                    "raw_state": unit.raw_state.value,
                    "input_state": unit.input_state.value,
                    "campaign_state": unit.campaign_state.value,
                    "display_state": unit.display_state,
                    "counts": {
                        name: _count_value(value, missing)
                        for name, value in unit.counts.mapping().items()
                    },
                    "raw_identity": unit.raw_identity,
                    "input_identity": unit.input_identity,
                    "run_identity": unit.run_identity,
                    "formal_launch_consumed": unit.formal_launch_consumed,
                    "source_attempt_count": unit.source_attempt_count,
                    "contained_child_launch_count": unit.contained_child_launch_count,
                    "tool_evidence": {
                        "cli_artifact_sha256": unit.cli_artifact_sha256,
                        "cli_version": unit.cli_version,
                        "managed_binding": unit.managed_binding.mapping()
                        if unit.managed_binding
                        else None,
                        "state": "available"
                        if unit.cli_artifact_sha256 and unit.cli_version
                        else missing.value,
                    },
                    "identity_state": "available"
                    if unit.raw_identity and unit.input_identity
                    else missing.value,
                    "discrepancies": [x.value for x in unit.discrepancies],
                }
            )
        totals: dict[str, object] = {}
        for name in P0Counts.__dataclass_fields__:
            values = [getattr(u.counts, name) for u in self.units]
            totals[name] = _count_value(
                sum(v for v in values if v is not None)
                if all(v is not None for v in values)
                else None,
                missing,
            )
        observations: list[dict[str, object]] = []
        for ordinal, institution, raw, deduplicated in (
            (1, "AUB", 37069, 23220),
            (2, "SwiftPass(HongKong)", 14052, 8921),
        ):
            unit = self.units[ordinal - 1]
            observations.append(
                {
                    "institution": institution,
                    "business_date": "2026-08-01",
                    "historical_raw": raw,
                    "historical_deduplicated": deduplicated,
                    "current_raw": unit.counts.raw_count,
                    "current_accepted": unit.counts.accepted_count,
                    "raw_delta": None
                    if unit.counts.raw_count is None
                    else unit.counts.raw_count - raw,
                    "accepted_delta": None
                    if unit.counts.accepted_count is None
                    else unit.counts.accepted_count - deduplicated,
                    "acceptance_assertion": False,
                    "cause_state": "unknown" if not unit.discrepancies else "available",
                    "reason_codes": [x.value for x in unit.discrepancies],
                }
            )
        return {
            "schema_version": 1,
            "campaign_id": self.manifest.campaign_id,
            "manifest_sha256": self.manifest.manifest_sha256,
            "capability_state": self.capability_state.value,
            "campaign_state": self.campaign_state.value,
            "coverage": {
                "expected_units": 14,
                "business_dates": sorted(
                    {u.batch_identity.business_date.isoformat() for u in self.manifest.units}
                ),
                "institution_ids": [i.institution_id for i in self.manifest.institutions],
                "raw_complete_units": _coverage_count(
                    self.units, RawState.COMPLETE, "raw_state", self.capability_state
                ),
                "input_committed_units": _coverage_count(
                    self.units, InputState.COMMITTED, "input_state", self.capability_state
                ),
                "business_timezone": self.manifest.timezone,
                "source_timestamp_semantics": self.manifest.source_timestamp_semantics,
            },
            "units": rows,
            "totals": totals,
            "observations": observations,
            "limitations": [
                "p0_quality_counts_are_not_business_metrics",
                "timezone_unconfirmed",
                "historical_observations_are_not_acceptance_thresholds",
            ],
        }

    def to_json_bytes(self) -> bytes:
        return json.dumps(
            self.mapping(),
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

    def to_markdown(self) -> str:
        """Render only validated public fields, never free text from evidence."""
        lines = [
            "# P0 capability evidence",
            "",
            f"Campaign: `{self.manifest.campaign_id}`",
            f"Manifest: `{self.manifest.manifest_sha256}`",
            f"Capability: {self.capability_state.value}",
            f"Campaign state: {self.campaign_state.value}",
            "",
            "Coverage: 14 units; 2 institutions; 2026-08-01 through 2026-08-07; Asia/Shanghai.",
            "Source timestamps: timezone_unconfirmed. Counts describe extraction/input quality only.",
            "",
            "| Unit | Source effect | RAW | Input | Campaign | Display | RAW rows | Accepted |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for unit in self.units:
            lines.append(
                f"| {unit.ordinal} | {unit.source_effect.value} | {unit.raw_state.value} | "
                f"{unit.input_state.value} | {unit.campaign_state.value} | {unit.display_state} | "
                f"{_render_count(unit.counts.raw_count)} | {_render_count(unit.counts.accepted_count)} |"
            )
        lines += [
            "",
            "Full canonical evidence (including quality counts, identities, tool evidence and comparisons):",
            "",
            "```json",
            self.to_json_bytes().decode("utf-8"),
            "```",
            "",
        ]
        return "\n".join(lines)


def _render_count(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _coverage_count(
    units: tuple[P0UnitReport, ...],
    complete: RawState | InputState,
    attribute: str,
    capability: CapabilityState,
) -> dict[str, object]:
    states = [getattr(unit, attribute) for unit in units]
    unknown = sum(state in {RawState.UNKNOWN, InputState.UNKNOWN} for state in states)
    return {
        "confirmed": sum(state is complete for state in states),
        "unknown_units": unknown,
        "state": (
            CapabilityState.UNAVAILABLE.value
            if capability is CapabilityState.UNAVAILABLE
            else CapabilityState.UNKNOWN.value
            if unknown
            else CapabilityState.AVAILABLE.value
        ),
    }


def build_report(
    manifest: P0CampaignManifest, evidence: tuple[P0UnitReport, ...] | None
) -> P0CapabilityReport:
    """Fill missing scope with unknown evidence, never with synthetic counts."""
    if type(manifest) is not P0CampaignManifest:
        raise TypeError("p0.invalid_manifest")
    manifest.verify_integrity()
    supplied: dict[int, P0UnitReport] = {}
    if evidence is not None:
        if type(evidence) is not tuple:
            raise TypeError("p0.invalid_report_evidence")
        for unit in evidence:
            if type(unit) is not P0UnitReport or unit.ordinal in supplied:
                raise ValueError("p0.duplicate_or_invalid_unit")
            reasons = set(unit.discrepancies)
            counts = unit.counts
            extracted = (
                counts.cli_row_count,
                counts.cli_total_rows,
                counts.parsed_count,
                counts.raw_count,
            )
            present = [x for x in extracted if x is not None]
            if len(set(present)) > 1:
                reasons.add(DiscrepancyReason.INCOMPLETE_EXTRACTION)
            if unit.raw_state is RawState.COMPLETE and len(present) == 4 and len(set(present)) != 1:
                raise ValueError("p0.contradictory_raw_completeness")
            if counts.conflict_count:
                reasons.add(DiscrepancyReason.SAME_KEY_CONTENT_CHANGE)
            supplied[unit.ordinal] = replace(
                unit, discrepancies=tuple(sorted(reasons, key=lambda x: x.value))
            )
    units = tuple(
        supplied.get(
            n,
            P0UnitReport(
                n, SourceEffect.UNKNOWN, RawState.UNKNOWN, InputState.UNKNOWN, CampaignState.UNKNOWN
            ),
        )
        for n in range(1, 15)
    )
    if evidence is None:
        capability = CapabilityState.UNAVAILABLE
    elif len(supplied) == 14 and all(
        u.input_state is InputState.COMMITTED
        and u.raw_identity
        and u.input_identity
        and all(x is not None for x in u.counts.mapping().values())
        for u in units
    ):
        capability = CapabilityState.AVAILABLE
    else:
        capability = CapabilityState.DEGRADED
    campaign = (
        CampaignState.HALTED
        if any(u.campaign_state is CampaignState.HALTED for u in units)
        else CampaignState.UNKNOWN
        if any(u.campaign_state is CampaignState.UNKNOWN for u in units)
        else CampaignState.COMPLETE
        if all(u.input_state is InputState.COMMITTED for u in units)
        else CampaignState.OPEN
    )
    return P0CapabilityReport(manifest, units, capability, campaign)


def from_campaign_evidence(
    manifest: P0CampaignManifest, evidence: P0CampaignEvidence
) -> P0CapabilityReport:
    """Adapt typed Task 3 references; absent quality/tool evidence stays unknown."""
    if (
        evidence.campaign_id != manifest.campaign_id
        or evidence.manifest_sha256 != manifest.manifest_sha256
    ):
        raise ValueError("p0.campaign_mismatch")
    units: list[P0UnitReport] = []
    for unit in evidence.units:
        if type(unit.ordinal) is not int or not 1 <= unit.ordinal <= 14:
            raise ValueError("p0.invalid_ordinal")
        scope = manifest.units[unit.ordinal - 1]
        if (
            unit.source_resource_id != scope.batch_identity.source_resource_id
            or unit.institution_id != scope.batch_identity.institution_id
            or unit.business_date != scope.batch_identity.business_date
            or unit.source_alias != scope.source_alias
        ):
            raise ValueError("p0.scope_mismatch")
        raw = RawState.COMPLETE if unit.smartbi_package_id is not None else RawState.ABSENT
        input_state = (
            InputState.COMMITTED if unit.input_version_id is not None else InputState.ABSENT
        )
        source = (
            SourceEffect.ATTEMPTED if unit.formal_launch_consumed else SourceEffect.NOT_ATTEMPTED
        )
        if unit.state.value == "unresolved":
            source = SourceEffect.UNKNOWN
        if unit.state.value == "failed":
            source = SourceEffect.FAILED
        if unit.state.value == "not_attempted":
            input_state = InputState.ABSENT
        units.append(
            P0UnitReport(
                unit.ordinal,
                source,
                raw,
                input_state,
                CampaignState.HALTED
                if unit.control_state == "halted"
                else CampaignState.COMPLETE
                if unit.control_state == "complete"
                else CampaignState.OPEN,
                P0Counts(
                    unit.cli_row_count,
                    unit.cli_total_rows,
                    unit.parsed_row_count,
                    unit.manifest_raw_row_count,
                ),
                input_identity=unit.input_version_id,
                run_identity=unit.intent_token,
                formal_launch_consumed=unit.formal_launch_consumed,
            )
        )
    return build_report(manifest, tuple(units))


def readiness_payload(report: P0ReadinessReport) -> dict[str, object]:
    """Fix Task 3's legacy sentinel at the public model boundary."""
    unavailable = any(code.value == "probe_unavailable" for code in report.finding_codes)
    return {
        "ready": report.ready and not unavailable,
        "capability_state": "unavailable" if unavailable else "available",
        "readiness_sha256": None if unavailable else report.readiness_sha256,
        "attestation_sha256": report.attestation_sha256,
        "finding_codes": [code.value for code in report.finding_codes],
        "unit_count": None if unavailable else report.unit_count,
        "census": None
        if unavailable
        else {name: getattr(report.census, name) for name in report.census.__dataclass_fields__},
    }
