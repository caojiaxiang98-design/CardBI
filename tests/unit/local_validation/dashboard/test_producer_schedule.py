"""S2B protocol/replay tests, not a dynamic schedule compiler acceptance suite."""

import importlib
import importlib.util

import pytest

from cardbi.contracts.report_input import SafeCode, SnapshotContractError


def api():
    for name in ("producer_schedule", "producer_outcomes"):
        assert importlib.util.find_spec(f"cardbi.local_validation.dashboard.{name}"), (
            "bounded S2B protocol module missing"
        )
    return tuple(
        importlib.import_module(f"cardbi.local_validation.dashboard.{name}")
        for name in ("producer_schedule", "producer_outcomes")
    )


def population(s, variant="b"):
    return s.PopulationKey("a" * 64, variant * 64)


def step(s, ordinal, operation=None, variant="b"):
    operation = operation or s.Operation.METRIC
    return s.EvaluationStep(ordinal, operation, "c" * 64, population(s, variant))


def test_supplied_outcome_arrival_order_cannot_change_first_business_failure():
    s, o = api()
    first, later = step(s, 0), step(s, 1)
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, (first, later))
    outcomes = (
        o.StepOutcome(later, SafeCode.INVALID_MONEY),
        o.StepOutcome(first, SafeCode.INVALID_COUNT),
    )
    failure = o.canonical_first_failure(schedule, outcomes)
    assert failure.step == first and failure.code == SafeCode.INVALID_COUNT
    with pytest.raises(SnapshotContractError) as caught:
        o.replay_schedule(schedule, outcomes)
    assert caught.value.code == "INVALID_COUNT"


@pytest.mark.parametrize("mutation", ["missing", "extra", "duplicate", "population", "request"])
def test_corrupt_outcomes_are_protocol_errors_even_after_earlier_business_failure(mutation):
    from dataclasses import replace

    s, o = api()
    first, later = step(s, 0), step(s, 1)
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, (first, later))
    outcomes = (o.StepOutcome(first, SafeCode.INVALID_COUNT), o.StepOutcome(later))
    if mutation == "missing":
        outcomes = outcomes[:1]
    elif mutation == "extra":
        outcomes += (o.StepOutcome(step(s, 2)),)
    elif mutation == "duplicate":
        outcomes = (outcomes[0], outcomes[0])
    elif mutation == "population":
        outcomes = (outcomes[0], o.StepOutcome(step(s, 1, variant="d")))
    else:
        outcomes = (outcomes[0], o.StepOutcome(replace(later, request_digest="d" * 64)))
    with pytest.raises(s.ProducerProtocolError) as caught:
        o.replay_schedule(schedule, outcomes)
    assert str(caught.value) == "INVALID_PRODUCER_PROTOCOL"
    assert not isinstance(caught.value, SnapshotContractError)


def test_success_replay_preserves_repeated_exact_population_and_barrier_positions():
    s, o = api()
    steps = (
        step(s, 0),
        step(s, 1, s.Operation.DIMENSION_ROW),
        step(s, 2, s.Operation.TABLE_ROW),
        step(s, 3),
        step(s, 4, variant="d"),
    )
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, steps)
    outcomes = tuple(o.StepOutcome(item) for item in reversed(steps))
    assert o.canonical_first_failure(schedule, outcomes) is None
    assert o.replay_schedule(schedule, outcomes) == steps


@pytest.mark.parametrize("kind", ["OPTIONS_SINGLE", "OPTIONS_BATCH"])
def test_options_protocol_rejects_arithmetic_steps(kind):
    s, o = api()
    prepare = s.EvaluationStep(0, s.Operation.PREPARE, "a" * 64)
    page = s.EvaluationStep(1, s.Operation.OPTION_PAGE, "b" * 64)
    schedule = s.EvaluationSchedule(s.OutputKind[kind], (prepare, page))
    assert o.replay_schedule(schedule, (o.StepOutcome(page), o.StepOutcome(prepare))) == (
        prepare,
        page,
    )
    for operation in (
        s.Operation.STRUCTURAL,
        s.Operation.METRIC,
        s.Operation.RANK_SCORE,
        s.Operation.SHARE,
        s.Operation.TABLE_ROW,
    ):
        with pytest.raises(s.ProducerProtocolError):
            s.EvaluationSchedule(s.OutputKind[kind], (step(s, 0, operation),))


@pytest.mark.parametrize(
    "mutation", ["bool", "gap", "reversed", "mutable", "operation", "digest", "population", "kind"]
)
def test_schedule_rejects_malformed_closed_protocol(mutation):
    from dataclasses import replace

    s, _ = api()
    with pytest.raises(s.ProducerProtocolError):
        if mutation == "bool":
            step(s, True)
        elif mutation == "gap":
            s.EvaluationSchedule(s.OutputKind.VIEW, (step(s, 1),))
        elif mutation == "reversed":
            s.EvaluationSchedule(s.OutputKind.VIEW, (step(s, 1), step(s, 0)))
        elif mutation == "mutable":
            s.EvaluationSchedule(s.OutputKind.VIEW, [step(s, 0)])
        elif mutation == "operation":
            step(s, 0, "metric")
        elif mutation == "digest":
            replace(step(s, 0), request_digest="secret/path")
        elif mutation == "population":
            replace(step(s, 0), population=None)
        else:
            s.EvaluationSchedule("view", ())


@pytest.mark.parametrize("mode", ["same_money", "same_count", "across_grains"])
def test_structural_witness_selection_matches_accepted_real_merge_oracle(mode):
    from tests.helpers import producer_trace as oracle
    from cardbi.local_validation.dashboard.query_core import _QueryMetrics

    s, o = api()
    cells, expected = oracle.failure_cells(mode)
    observed = oracle.trace(lambda: _QueryMetrics(cells).values(cells, ("PHP",)))
    assert observed.error == expected
    merge = step(s, 0, s.Operation.STRUCTURAL)
    first_cell = min(c.cell_id for c in cells)
    if mode == "same_money":
        candidates = (
            o.StructuralFailure(first_cell, o.Primitive.SUCCESS_COUNT),
            o.StructuralFailure(first_cell, o.Primitive.ATTEMPT_AMOUNT),
        )
    elif mode == "same_count":
        candidates = (o.StructuralFailure(first_cell, o.Primitive.SUCCESS_COUNT),)
    else:
        later_cell = min(c.cell_id for c in cells if c.dimensions != cells[0].dimensions)
        candidates = (
            o.StructuralFailure(later_cell, o.Primitive.ATTEMPT_AMOUNT),
            o.StructuralFailure(first_cell, o.Primitive.SUCCESS_COUNT),
        )
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, (merge,))
    outcome = o.StructuralOutcome(merge, candidates)
    failure = o.canonical_first_failure(schedule, (outcome,))
    assert failure.code.value == observed.error
    assert failure.first_cell_id == first_cell
    with pytest.raises(SnapshotContractError) as caught:
        o.replay_schedule(schedule, (outcome,))
    assert caught.value.code == observed.error


@pytest.mark.parametrize(
    "primitive",
    ["ATTEMPT_AMOUNT", "SUCCESS_AMOUNT", "SUCCESS_COUNT", "FAILED_COUNT", "TERMINAL_COUNT"],
)
def test_all_structural_primitive_priority_pairs(primitive):
    s, o = api()
    order = [
        o.Primitive[name]
        for name in (
            "ATTEMPT_AMOUNT",
            "SUCCESS_AMOUNT",
            "SUCCESS_COUNT",
            "FAILED_COUNT",
            "TERMINAL_COUNT",
        )
    ]
    selected = o.Primitive[primitive]
    merge = step(s, 0, s.Operation.STRUCTURAL)
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, (merge,))
    # Every suffix must choose its first primitive, regardless of arrival order.
    candidates = tuple(
        o.StructuralFailure("1" * 64, item) for item in reversed(order[order.index(selected) :])
    )
    result = o.canonical_first_failure(schedule, (o.StructuralOutcome(merge, candidates),))
    assert result.primitive is selected
    assert result.code == (
        SafeCode.INVALID_MONEY if primitive.endswith("AMOUNT") else SafeCode.INVALID_COUNT
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate",
        "mutable",
        "primitive",
        "cell",
        "wrong_step",
        "wrong_outcome",
        "code",
        "code_string",
        "outcome_list",
    ],
)
def test_structural_and_verdict_envelopes_are_closed(mutation):
    s, o = api()
    merge = step(s, 0, s.Operation.STRUCTURAL)

    def witness():
        return o.StructuralFailure("1" * 64, o.Primitive.ATTEMPT_AMOUNT)

    with pytest.raises(s.ProducerProtocolError):
        if mutation == "duplicate":
            o.StructuralOutcome(merge, (witness(), witness()))
        elif mutation == "mutable":
            o.StructuralOutcome(merge, [witness()])
        elif mutation == "primitive":
            o.StructuralFailure("1" * 64, "attempt_amount")
        elif mutation == "cell":
            o.StructuralFailure("private/path", o.Primitive.ATTEMPT_AMOUNT)
        elif mutation == "wrong_step":
            o.StructuralOutcome(step(s, 0), ())
        elif mutation == "wrong_outcome":
            o.StepOutcome(merge)
        elif mutation == "code":
            o.StepOutcome(step(s, 0), SafeCode.ZERO_DENOMINATOR)
        elif mutation == "code_string":
            o.StepOutcome(step(s, 0), "INVALID_COUNT")
        else:
            o.replay_schedule(s.EvaluationSchedule(s.OutputKind.VIEW, (merge,)), [])


def test_structural_success_and_empty_fragment_have_explicit_receipts():
    s, o = api()
    merge = step(s, 0, s.Operation.STRUCTURAL)
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, (merge,))
    assert o.replay_schedule(schedule, (o.StructuralOutcome(merge, ()),)) == (merge,)
    assert o.replay_schedule(s.EvaluationSchedule(s.OutputKind.VIEW, ()), ()) == ()


def test_real_selected_label_barrier_precedes_later_comparison_money_outcome():
    """A manually resolved fragment, NOT compilation from raw categories."""
    from tests.helpers import producer_trace as oracle
    from cardbi.local_validation.dashboard import presentation as p
    from cardbi.local_validation.dashboard.contracts import DashboardQuery, DashboardSelection

    s, o = api()
    rows = [
        dict(day=17, card_type="bad\nlabel"),
        dict(day=15, merchant_id="old-a", amount=oracle.MAX_MONEY),
        dict(day=15, merchant_id="old-b", amount=oracle.MAX_MONEY),
    ]

    def observe(rows):
        dataset = oracle.dataset(rows, comparison=True)
        query = DashboardQuery(dataset.snapshot_id, DashboardSelection(dataset.scope))
        return oracle.trace(lambda: p.project_dashboard(dataset, query))

    bad = observe(rows)
    good = observe([dict(r, card_type="good") if r.get("day") == 17 else r for r in rows])
    errors = [e for e in bad.events if e["phase"] == "error"]
    assert (errors[0]["kind"], errors[0]["name"], bad.error, good.error) == (
        "dto",
        "DashboardTableRow",
        "INVALID_CONTRACT",
        "INVALID_MONEY",
    )
    steps = (
        step(s, 0),
        step(s, 1, s.Operation.DIMENSION_ROW),
        step(s, 2, s.Operation.TABLE_ROW),
        step(s, 3, variant="d"),
    )
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, steps)
    outcomes = (
        o.StepOutcome(steps[3], SafeCode(good.error)),
        o.StepOutcome(steps[2], SafeCode(bad.error)),
        o.StepOutcome(steps[1]),
        o.StepOutcome(steps[0]),
    )
    failure = o.canonical_first_failure(schedule, outcomes)
    assert failure.step.operation is s.Operation.TABLE_ROW
    assert failure.code.value == bad.error


@pytest.mark.parametrize("change", ["context", "operation"])
def test_outcome_cannot_alias_another_context_or_barrier(change):
    from dataclasses import replace

    s, o = api()
    expected = step(s, 0)
    foreign = (
        replace(expected, population=s.PopulationKey("d" * 64, "b" * 64))
        if change == "context"
        else replace(expected, operation=s.Operation.RANK_SCORE)
    )
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, (expected,))
    with pytest.raises(s.ProducerProtocolError):
        o.replay_schedule(schedule, (o.StepOutcome(foreign),))


def test_step_order_precedes_grain_and_primitive_order_across_rank_groups():
    s, o = api()
    raw_a = step(s, 0, s.Operation.STRUCTURAL)
    raw_b = step(s, 1, s.Operation.STRUCTURAL, variant="d")
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, (raw_a, raw_b))
    result = o.canonical_first_failure(
        schedule,
        (
            o.StructuralOutcome(
                raw_b, (o.StructuralFailure("0" * 64, o.Primitive.ATTEMPT_AMOUNT),)
            ),
            o.StructuralOutcome(
                raw_a, (o.StructuralFailure("f" * 64, o.Primitive.TERMINAL_COUNT),)
            ),
        ),
    )
    assert result.step == raw_a
    assert result.code == SafeCode.INVALID_COUNT
    assert result.primitive is o.Primitive.TERMINAL_COUNT


def test_replay_revalidates_supplied_envelopes_before_business_selection():
    s, o = api()
    expected = step(s, 0)
    outcome = o.StepOutcome(expected, SafeCode.INVALID_COUNT)
    # Simulate corruption at an untrusted deserialization boundary.
    object.__setattr__(outcome, "code", "sensitive external error")
    with pytest.raises(s.ProducerProtocolError) as caught:
        o.replay_schedule(s.EvaluationSchedule(s.OutputKind.VIEW, (expected,)), (outcome,))
    assert str(caught.value) == "INVALID_PRODUCER_PROTOCOL"


def test_prepare_unauthorized_verdict_preserves_business_error():
    s, o = api()
    prepare = step(s, 0, s.Operation.PREPARE)
    schedule = s.EvaluationSchedule(s.OutputKind.VIEW, (prepare,))
    with pytest.raises(SnapshotContractError) as caught:
        o.replay_schedule(schedule, (o.StepOutcome(prepare, SafeCode.UNAUTHORIZED),))
    assert caught.value.code == "UNAUTHORIZED"
