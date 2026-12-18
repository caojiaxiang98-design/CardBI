"""Inactive S2B closed replay protocol; dynamic schedule compilation is PENDING.

These are supplied *resolved* steps, not a query/category-to-schedule compiler.
Rank expansion, coverage/masks, exact membership and DTO packet recipes still
need old-path differential proof. Ordinals preserve a supplied order; validation
cannot certify that it is the old order. No runtime consumer imports this module.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import NoReturn


class ProducerProtocolError(ValueError):
    """Internal malformed evidence, deliberately separate from business errors."""

    def __init__(self) -> None:
        super().__init__("INVALID_PRODUCER_PROTOCOL")


def _invalid() -> NoReturn:
    raise ProducerProtocolError() from None


def _digest(value: str) -> None:
    if (
        type(value) is not str
        or len(value) != 64
        or any(c not in "0123456789abcdef" for c in value)
    ):
        _invalid()


class OutputKind(StrEnum):
    VIEW = "view"
    OPTIONS_SINGLE = "options_single"
    OPTIONS_BATCH = "options_batch"


class Operation(StrEnum):
    PREPARE = "prepare"
    OPTION_PAGE = "option_page"
    STRUCTURAL = "structural"
    METRIC = "metric"
    RANK_SCORE = "rank_score"
    SHARE = "share"
    DIMENSION_ROW = "dimension_row"
    TABLE_ROW = "table_row"
    METRIC_REFERENCE = "metric_reference"
    CAPABILITY = "capability"
    MODULE = "module"
    TABLE = "table"
    CHAPTER = "chapter"
    CONCLUSION = "conclusion"
    POINT = "point"
    SERIES = "series"
    CHART = "chart"
    VIEW = "view"


@dataclass(frozen=True, slots=True, repr=False)
class PopulationKey:
    """Declared exact context + membership identities; neither certifies authority.

    Context must distinguish window/filter/bucket definitions and read identity;
    membership must distinguish exact subsets, including bucket variants. A later
    trusted producer must establish those bindings, not merely supply hashes.
    """

    context_digest: str
    membership_digest: str

    def __post_init__(self) -> None:
        if type(self) is not PopulationKey:
            _invalid()
        _digest(self.context_digest)
        _digest(self.membership_digest)


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationStep:
    """One resolved operation/barrier, in old execution order including repeats.

    request_digest names the exact request/mask or DTO packet/label recipe. Its
    binding is a future compiler/executor obligation. Raw labels, callbacks,
    cells and metric operands are intentionally absent from this protocol slice.
    A rank group/selected row is its own step, never an unordered batch.
    """

    ordinal: int
    operation: Operation
    request_digest: str
    population: PopulationKey | None = None

    def __post_init__(self) -> None:
        if type(self) is not EvaluationStep or type(self.ordinal) is not int or self.ordinal < 0:
            _invalid()
        if type(self.operation) is not Operation:
            _invalid()
        _digest(self.request_digest)
        if self.population is not None:
            if type(self.population) is not PopulationKey:
                _invalid()
            self.population.__post_init__()
        if (
            self.operation
            in (Operation.STRUCTURAL, Operation.METRIC, Operation.RANK_SCORE, Operation.SHARE)
            and self.population is None
        ):
            _invalid()


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationSchedule:
    """Finite resolved fragment, NOT a complete-view or staged-branch certificate.

    Even an empty fragment is legal. Options admit preparation/page operations
    only; correct seven-page order and service admission remain compiler work.
    No new public limits, metric memo or eager DTO validation live here.
    """

    output_kind: OutputKind
    steps: tuple[EvaluationStep, ...]

    def __post_init__(self) -> None:
        if type(self) is not EvaluationSchedule or type(self.output_kind) is not OutputKind:
            _invalid()
        if type(self.steps) is not tuple:
            _invalid()
        for ordinal, step in enumerate(self.steps):
            if type(step) is not EvaluationStep:
                _invalid()
            step.__post_init__()
            if step.ordinal != ordinal:
                _invalid()
            if self.output_kind is not OutputKind.VIEW and step.operation not in (
                Operation.PREPARE,
                Operation.OPTION_PAGE,
            ):
                _invalid()
