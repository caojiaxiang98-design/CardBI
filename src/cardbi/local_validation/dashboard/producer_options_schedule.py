"""Inactive, bounded options-only compiler over the S2B replay protocol.

One prepare precedes one single page or the seven DIMENSIONS first pages. The
canonical descriptors explicitly bind the closed query, declared read identity,
scope, facet predicate and raw continuation to each step. Hashes name these
descriptors; they prove neither source authority nor exact observed membership.

This module receives no dataset/cells, checks no known domain, performs no
arithmetic and executes no page. Prepare still owes authenticated content,
snapshot/scope and known-selection validation in the actual old order. Pages
still owe lexical ordering, selected values, DTO construction and cursor binding.
Raw after_value is an internal key, never an authenticated transport cursor.
VIEW ranking/coverage/barrier compilation and runtime integration remain pending.
"""

from dataclasses import dataclass
from hashlib import sha256
import json

from cardbi.contracts.report_input import _canonical, _wire
from cardbi.local_validation.contracts import LocalMerchantKey
from .contracts import DashboardQuery, _source_value
from .producer_schedule import (
    EvaluationSchedule,
    EvaluationStep,
    Operation,
    OutputKind,
    PopulationKey,
    _digest,
    _invalid,
)
from .query_contracts import DIMENSIONS, OptionKey
from .serialization import from_json, to_json


@dataclass(frozen=True, slots=True, repr=False)
class OptionsStepBinding:
    """Canonical immutable recipes, not validated outcomes or authority tokens.

    context_json identifies scope/read; membership_json declares the population
    predicate within it. Neither declares actual source cell/member identities.
    request_json includes selected values even when a facet omits its own filter.
    """

    step: EvaluationStep
    request_json: bytes
    context_json: bytes
    membership_json: bytes


@dataclass(frozen=True, slots=True, repr=False)
class CompiledOptionsSchedule:
    schedule: EvaluationSchedule
    bindings: tuple[OptionsStepBinding, ...]


def compile_options_schedule(
    query: DashboardQuery,
    *,
    dataset_sha256: str,
    output_kind: OutputKind,
    dimension: str | None = None,
    after_value: OptionKey | None = None,
    limit: int = 50,
) -> CompiledOptionsSchedule:
    """Compile a closed options request; malformed inputs are protocol failures.

    dataset_sha256 is only the declared held read identity. Authorization,
    publication/receipt integrity and cursor authentication belong to the caller's
    future trusted adapter, never to a digest or a caller validity boolean.
    At most eight steps/bindings are produced, independently of domain size.
    """
    if type(output_kind) is not OutputKind or output_kind not in (
        OutputKind.OPTIONS_SINGLE,
        OutputKind.OPTIONS_BATCH,
    ):
        _invalid()
    if type(limit) is not int or not 1 <= limit <= 100:
        _invalid()
    _digest(dataset_sha256)
    dimensions: tuple[str, ...]
    if output_kind is OutputKind.OPTIONS_BATCH:
        if dimension is not None or after_value is not None:
            _invalid()
        dimensions = DIMENSIONS
    else:
        if type(dimension) is not str or dimension not in DIMENSIONS:
            _invalid()
        dimensions = (dimension,)
    try:
        if type(query) is not DashboardQuery:
            _invalid()
        # The strict closed decoder also pins nested init=False versions. Retain
        # immutable bytes, not references to caller DTOs, in the resulting recipe.
        closed = from_json(to_json(query), DashboardQuery)
        if after_value is not None:
            if dimension == "merchant_keys":
                if type(after_value) is not LocalMerchantKey:
                    _invalid()
                after_value.__post_init__()
                _source_value(after_value.institution_id)
                _source_value(after_value.merchant_id, 255)
            else:
                if type(after_value) is not str:
                    _invalid()
                _source_value(after_value)
    except ValueError, TypeError, ArithmeticError, AttributeError, RecursionError:
        _invalid()

    query_wire: object = json.loads(to_json(closed))
    context = _canonical(
        dict(
            domain="cardbi.producer-options-context.v1",
            snapshot_id=closed.snapshot_id,
            dataset_sha256=dataset_sha256,
            scope=json.loads(to_json(closed.selection.scope)),
        )
    )
    bindings: list[OptionsStepBinding] = []

    def bind(operation: Operation, facet: str | None) -> None:
        # Prepare sees the entire scoped population, before any cross-filtering.
        # Each page ignores exactly its own dimension, retaining all other filters.
        membership = _canonical(
            dict(
                domain="cardbi.producer-options-membership.v1",
                ignore_dimension=facet,
                filters={}
                if facet is None
                else {
                    name: _wire(getattr(closed.selection, name))
                    for name in DIMENSIONS
                    if name != facet
                },
            )
        )
        request = _canonical(
            dict(
                domain="cardbi.producer-options-request.v1",
                operation=operation.value,
                query=query_wire,
                dataset_sha256=dataset_sha256,
                dimension=facet,
                after_value=None if facet is None else _wire(after_value),
                limit=None if facet is None else limit,
            )
        )
        step = EvaluationStep(
            len(bindings),
            operation,
            sha256(request).hexdigest(),
            PopulationKey(sha256(context).hexdigest(), sha256(membership).hexdigest()),
        )
        bindings.append(OptionsStepBinding(step, request, context, membership))

    bind(Operation.PREPARE, None)
    for facet in dimensions:
        bind(Operation.OPTION_PAGE, facet)
    return CompiledOptionsSchedule(
        EvaluationSchedule(output_kind, tuple(b.step for b in bindings)),
        tuple(bindings),
    )
