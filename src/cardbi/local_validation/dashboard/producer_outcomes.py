"""Inactive S2B supplied-outcome replay, not arithmetic, DTO execution or authority.

All envelopes are validated before business replay: malformed/missing/foreign
outcomes invalidate the evidence, even after an earlier supplied business error.
Only valid evidence participates in canonical first-error selection. Later
business codes are not evaluated or globally prioritized. Successful replay
returns step receipts, NOT metric values or public DTOs. Schedule compilation,
scalar/partition evaluation and real DTO barriers are still PENDING.
"""

from dataclasses import dataclass
from enum import IntEnum

from cardbi.contracts.report_input import SafeCode, SnapshotContractError
from .producer_schedule import EvaluationSchedule, EvaluationStep, Operation, _digest, _invalid


class Primitive(IntEnum):
    ATTEMPT_AMOUNT = 0
    SUCCESS_AMOUNT = 1
    SUCCESS_COUNT = 2
    FAILED_COUNT = 3
    TERMINAL_COUNT = 4


@dataclass(frozen=True, slots=True, repr=False)
class StructuralFailure:
    """Declared failing grain witness; completeness/provenance is NOT established.

    first_cell_id must be the minimum canonical cell ID of the exact grain in
    this step's population. This module cannot prove that producer obligation.
    No population-wide range verdict may be passed off as a grain witness.
    """

    first_cell_id: str
    primitive: Primitive

    def __post_init__(self) -> None:
        if type(self) is not StructuralFailure or type(self.primitive) is not Primitive:
            _invalid()
        _digest(self.first_cell_id)


@dataclass(frozen=True, slots=True, repr=False)
class StructuralOutcome:
    step: EvaluationStep
    failures: tuple[StructuralFailure, ...]

    def __post_init__(self) -> None:
        if type(self) is not StructuralOutcome or type(self.step) is not EvaluationStep:
            _invalid()
        self.step.__post_init__()
        if self.step.operation is not Operation.STRUCTURAL or type(self.failures) is not tuple:
            _invalid()
        seen: set[tuple[str, Primitive]] = set()
        for failure in self.failures:
            if type(failure) is not StructuralFailure:
                _invalid()
            failure.__post_init__()
            key = (failure.first_cell_id, failure.primitive)
            if key in seen:
                _invalid()
            seen.add(key)


@dataclass(frozen=True, slots=True, repr=False)
class StepOutcome:
    """Supplied safe business verdict, never a source/SQL validity certificate.

    None means successful execution was supplied, not zero or unavailable.
    Capability reasons (e.g. ZERO_DENOMINATOR) are not exception verdicts.
    """

    step: EvaluationStep
    code: SafeCode | None = None

    def __post_init__(self) -> None:
        if type(self) is not StepOutcome or type(self.step) is not EvaluationStep:
            _invalid()
        self.step.__post_init__()
        if self.step.operation is Operation.STRUCTURAL:
            _invalid()
        if self.code is not None and (
            type(self.code) is not SafeCode or self.code not in _FAILURE_CODES
        ):
            _invalid()


# Exception verdicts supported by this fragment protocol. Availability reasons
# belong to future metric packets; they must not become public exceptions here.
_FAILURE_CODES = frozenset(
    {
        SafeCode.UNAUTHORIZED,
        SafeCode.INVALID_CONTRACT,
        SafeCode.INVALID_COUNT,
        SafeCode.INVALID_MONEY,
        SafeCode.INVALID_ID,
        SafeCode.INVALID_DIGEST,
        SafeCode.INVALID_TIME,
        SafeCode.INVALID_WINDOW,
        SafeCode.MUTABLE_VALUE,
        SafeCode.DUPLICATE_INPUT,
        SafeCode.INPUT_MISMATCH,
        SafeCode.UNKNOWN_DIMENSION,
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class FailureAt:
    step: EvaluationStep
    code: SafeCode
    first_cell_id: str | None = None
    primitive: Primitive | None = None


def canonical_first_failure(
    schedule: EvaluationSchedule, outcomes: tuple[StepOutcome | StructuralOutcome, ...]
) -> FailureAt | None:
    """Validate exact one-to-one binding, then select by supplied step order."""
    if type(schedule) is not EvaluationSchedule or type(outcomes) is not tuple:
        _invalid()
    schedule.__post_init__()
    if len(outcomes) != len(schedule.steps):
        _invalid()
    bound: dict[int, StepOutcome | StructuralOutcome] = {}
    for outcome in outcomes:
        if type(outcome) not in (StepOutcome, StructuralOutcome):
            _invalid()
        outcome.__post_init__()
        ordinal = outcome.step.ordinal
        if (
            ordinal >= len(schedule.steps)
            or outcome.step != schedule.steps[ordinal]
            or ordinal in bound
        ):
            _invalid()
        bound[ordinal] = outcome
    for step in schedule.steps:
        result = bound[step.ordinal]
        if isinstance(result, StructuralOutcome):
            if result.failures:
                first = min(result.failures, key=lambda f: (f.first_cell_id, f.primitive))
                code = (
                    SafeCode.INVALID_MONEY
                    if first.primitive in (Primitive.ATTEMPT_AMOUNT, Primitive.SUCCESS_AMOUNT)
                    else SafeCode.INVALID_COUNT
                )
                return FailureAt(step, code, first.first_cell_id, first.primitive)
        elif result.code is not None:
            return FailureAt(step, result.code)
    return None


def replay_schedule(
    schedule: EvaluationSchedule, outcomes: tuple[StepOutcome | StructuralOutcome, ...]
) -> tuple[EvaluationStep, ...]:
    """Raise only the earliest supplied business failure; otherwise return receipts."""
    failure = canonical_first_failure(schedule, outcomes)
    if failure is not None:
        raise SnapshotContractError(failure.code) from None
    return schedule.steps
