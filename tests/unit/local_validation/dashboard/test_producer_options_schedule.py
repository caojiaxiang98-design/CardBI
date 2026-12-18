"""Offline options compiler differential tests; no producer activation."""

from dataclasses import replace
from hashlib import sha256
import importlib
import importlib.util
import json

import pytest

from cardbi.contracts.report_input import _canonical, DateWindow, SafeCode, SnapshotContractError
from cardbi.local_validation.contracts import LocalMerchantKey
from cardbi.local_validation.dashboard.contracts import DashboardQuery, DashboardSelection
from cardbi.local_validation.dashboard.producer_schedule import (
    OutputKind,
    ProducerProtocolError,
)
from cardbi.local_validation.dashboard.producer_outcomes import StepOutcome, replay_schedule
from cardbi.local_validation.dashboard.query_contracts import DIMENSIONS
from cardbi.local_validation.dashboard.serialization import from_json, to_json
from tests.helpers.local_validation import principal, AUB
from tests.unit.local_validation.dashboard.test_query_service import setup
from tests.unit.local_validation.dashboard.test_producer_trace_oracle import oracle


def compiler():
    name = "cardbi.local_validation.dashboard.producer_options_schedule"
    assert importlib.util.find_spec(name), "dynamic options compiler missing"
    return importlib.import_module(name).compile_options_schedule


def compile_query(query, dataset, kind=OutputKind.OPTIONS_BATCH, **kwargs):
    return compiler()(query, dataset_sha256=dataset.dataset_sha256, output_kind=kind, **kwargs)


@pytest.mark.parametrize("kind", [OutputKind.OPTIONS_SINGLE, OutputKind.OPTIONS_BATCH])
@pytest.mark.parametrize("limit", [1, 50, 100])
def test_real_service_trace_order_and_explicit_request_population_binding(kind, limit):
    dataset, query, _, reads = setup()
    kwargs = {"dimension": "card_types"} if kind is OutputKind.OPTIONS_SINGLE else {}
    compiled = compile_query(query, dataset, kind, limit=limit, **kwargs)
    result = oracle().trace(
        lambda: (
            reads.options(query, "card_types", None, principal(), limit=limit)
            if kind is OutputKind.OPTIONS_SINGLE
            else reads.options_batch(query, principal(), limit=limit)
        )
    )
    assert result.error is None
    enters = [e for e in result.events if e["phase"] == "enter"]
    assert [e["kind"] for e in enters] == [s.operation.value for s in compiled.schedule.steps]
    dimensions = ("card_types",) if kind is OutputKind.OPTIONS_SINGLE else DIMENSIONS
    assert [e["dimension"] for e in enters[1:]] == list(dimensions)
    assert len(compiled.bindings) == len(compiled.schedule.steps)
    for step, binding in zip(compiled.schedule.steps, compiled.bindings, strict=True):
        assert binding.step == step
        assert step.request_digest == sha256(binding.request_json).hexdigest()
        assert step.population.context_digest == sha256(binding.context_json).hexdigest()
        assert step.population.membership_digest == sha256(binding.membership_json).hexdigest()
        request = json.loads(binding.request_json)
        assert from_json(_canonical(request["query"]), DashboardQuery) == query
        assert request["operation"] == step.operation.value
        context = json.loads(binding.context_json)
        assert context["dataset_sha256"] == dataset.dataset_sha256
        assert context["snapshot_id"] == query.snapshot_id
        assert context["scope"] == json.loads(to_json(query.selection.scope))
    assert (
        replay_schedule(compiled.schedule, tuple(StepOutcome(s) for s in compiled.schedule.steps))
        == compiled.schedule.steps
    )


@pytest.mark.parametrize("dimension", DIMENSIONS)
def test_binding_can_drive_actual_page_oracle_with_raw_continuation(dimension):
    from cardbi.local_validation.dashboard import query_core as q

    dataset, query, _, _ = setup()
    first = q.query_options(dataset, query, dimension, limit=1)
    after = first.next_after
    compiled = compile_query(
        query, dataset, OutputKind.OPTIONS_SINGLE, dimension=dimension, after_value=after, limit=1
    )
    request = json.loads(compiled.bindings[1].request_json)
    raw = request["after_value"]
    decoded = LocalMerchantKey(**raw) if type(raw) is dict else raw
    actual = oracle().trace(
        lambda: q.query_options(dataset, query, dimension, decoded, request["limit"])
    )
    assert actual.error is None
    assert actual.value == q.query_options(dataset, query, dimension, after, 1)
    assert request["dimension"] == dimension
    assert request["after_value"] == (
        json.loads(to_json(after)) if isinstance(after, LocalMerchantKey) else after
    )


def test_population_omits_only_own_filter_and_scope_includes_comparison():
    from cardbi.local_validation.dashboard import query_core as q
    from tests.unit.local_validation.dashboard.test_query import make_dataset
    from datetime import date

    dataset = make_dataset(
        days=(15, 16, 17, 18), comparison=DateWindow(date(2026, 10, 15), date(2026, 10, 16))
    )
    query = DashboardQuery(
        dataset.snapshot_id,
        DashboardSelection(dataset.scope, payment_channel_ids=("01",), card_types=("Debit card",)),
    )
    compiled = compile_query(query, dataset, limit=1)
    prepared = q.prepare_query(dataset, query)
    for binding, dimension in zip(compiled.bindings[1:], DIMENSIONS, strict=True):
        membership = json.loads(binding.membership_json)
        assert membership["ignore_dimension"] == dimension
        filters = membership["filters"]
        assert set(filters) == set(DIMENSIONS) - {dimension}
        # Compare descriptor membership against actual old-path cross-filtering.
        actual = tuple(
            c.cell_id for c in prepared.scoped if q.matches(c, query.selection, ignore=dimension)
        )
        described = tuple(
            c.cell_id
            for c in prepared.scoped
            if all(
                not values or q.dimension_value(c, name) in values
                for name, values in filters.items()
            )
        )
        assert actual == described
        assert json.loads(binding.context_json)["scope"]["comparison_window"] is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"dimension": None},
        {"dimension": []},
        {"dimension": True},
        {"dimension": "bad"},
        {"dimension": "card_types", "limit": True},
        {"dimension": "card_types", "limit": 0},
        {"dimension": "card_types", "limit": 101},
        {"dimension": "card_types", "after_value": 1},
        {"dimension": "card_types", "after_value": "bad\n"},
        {"dimension": "merchant_keys", "after_value": "merchant"},
        {"dimension": "card_types", "after_value": LocalMerchantKey(AUB, "merchant")},
    ],
)
def test_strict_single_dimension_limit_and_after_rejection(kwargs):
    dataset, query, _, _ = setup()
    with pytest.raises(ProducerProtocolError, match="^INVALID_PRODUCER_PROTOCOL$"):
        compile_query(query, dataset, OutputKind.OPTIONS_SINGLE, **kwargs)


@pytest.mark.parametrize(
    "kind,kwargs",
    [
        (OutputKind.VIEW, {}),
        ("options_batch", {}),
        (OutputKind.OPTIONS_BATCH, {"dimension": "card_types"}),
        (OutputKind.OPTIONS_BATCH, {"after_value": "x"}),
    ],
)
def test_no_view_or_ambiguous_batch_requests(kind, kwargs):
    dataset, query, _, _ = setup()
    with pytest.raises(ProducerProtocolError):
        compile_query(query, dataset, kind, **kwargs)


@pytest.mark.parametrize(
    "target,field,value",
    [
        ("query", "version", "future"),
        ("selection", "version", "future"),
        ("scope", "version", "future"),
        ("selection", "card_types", ["Visa"]),
        ("query", "selection", None),
        ("scope", "window", None),
        ("query", "snapshot_id", True),
    ],
)
def test_malformed_closed_query_tree_rejected_without_incidental_exceptions(target, field, value):
    dataset, query, _, _ = setup()
    obj = {"query": query, "selection": query.selection, "scope": query.selection.scope}[target]
    object.__setattr__(obj, field, value)
    with pytest.raises(ProducerProtocolError):
        compile_query(query, dataset)


def test_fingerprints_separate_requests_populations_and_read_identity():
    dataset, query, _, _ = setup()
    base = compile_query(query, dataset)
    changed = compile_query(
        replace(query, selection=replace(query.selection, card_types=("Debit card",))), dataset
    )
    # Own filter affects selected output/request but not the facet population.
    index = DIMENSIONS.index("card_types") + 1
    assert base.schedule.steps[index].population == changed.schedule.steps[index].population
    assert base.schedule.steps[index].request_digest != changed.schedule.steps[index].request_digest
    assert base.schedule.steps[1].population != changed.schedule.steps[1].population
    other_read = compiler()(query, dataset_sha256="f" * 64, output_kind=OutputKind.OPTIONS_BATCH)
    assert all(
        a.population != b.population for a, b in zip(base.schedule.steps, other_read.schedule.steps)
    )
    first = compile_query(
        query, dataset, OutputKind.OPTIONS_SINGLE, dimension="card_types", limit=1
    )
    more = compile_query(
        query, dataset, OutputKind.OPTIONS_SINGLE, dimension="card_types", limit=1, after_value="A"
    )
    assert first.schedule.steps[1].population == more.schedule.steps[1].population
    assert first.schedule.steps[1].request_digest != more.schedule.steps[1].request_digest
    with pytest.raises(ProducerProtocolError):
        replay_schedule(other_read.schedule, tuple(StepOutcome(s) for s in base.schedule.steps))


def test_digest_is_not_known_selection_authority_and_no_caller_validity_flag():
    import inspect

    dataset, query, _, reads = setup()
    bad = replace(query, selection=replace(query.selection, currencies=("USD",)))
    compiled = compile_query(bad, dataset)
    observed = oracle().trace(lambda: reads.options_batch(bad, principal()))
    assert observed.error == SafeCode.UNKNOWN_DIMENSION
    assert [e["kind"] for e in observed.events if e["phase"] == "enter"] == ["prepare"]
    outcomes = (StepOutcome(compiled.schedule.steps[0], SafeCode.UNKNOWN_DIMENSION),) + tuple(
        StepOutcome(s) for s in compiled.schedule.steps[1:]
    )
    with pytest.raises(SnapshotContractError) as caught:
        replay_schedule(compiled.schedule, outcomes)
    assert caught.value.code == observed.error
    assert set(inspect.signature(compiler()).parameters) == {
        "query",
        "dataset_sha256",
        "output_kind",
        "dimension",
        "after_value",
        "limit",
    }


@pytest.mark.parametrize("empty", [False, True])
def test_compiled_page_recipes_match_actual_batch_calls_and_results(monkeypatch, empty):
    from cardbi.local_validation.dashboard import query_core as q
    from tests.unit.local_validation.dashboard.test_query import make_dataset
    from tests.unit.local_validation.dashboard.test_query_service import Reader, service

    dataset = make_dataset(empty=empty, record_changes={0: {"merchant_id": "中文/商户"}})
    selection = DashboardSelection(dataset.scope)
    if not empty:
        selection = replace(selection, merchant_keys=(LocalMerchantKey(AUB, "中文/商户"),))
    query = DashboardQuery(dataset.snapshot_id, selection)
    compiled = compile_query(query, dataset, limit=1)
    original = q._prepared_options
    calls = []

    def observe(context, dimension, after_value, limit, query_digest):
        page = original(context, dimension, after_value, limit, query_digest)
        calls.append((context.query, dimension, after_value, limit, query_digest, page))
        return page

    monkeypatch.setattr(q, "_prepared_options", observe)
    batch = service(Reader(dataset)).options_batch(query, principal(), limit=1)
    assert len(calls) == 7
    for binding, call, page in zip(compiled.bindings[1:], tuple(calls), batch.pages, strict=True):
        request = json.loads(binding.request_json)
        assert from_json(_canonical(request["query"]), DashboardQuery) == call[0]
        assert (request["dimension"], request["after_value"], request["limit"]) == call[1:4]
        assert sha256(_canonical(request["query"])).hexdigest() == call[4]
        result = call[5]
        assert (result.options, result.selected) == (page.options, page.selected)
        # Execute the compiled recipe with the unchanged actual pure options path.
        decoded_query = from_json(_canonical(request["query"]), DashboardQuery)
        assert (
            q.query_options(dataset, decoded_query, request["dimension"], None, request["limit"])
            == result
        )


@pytest.mark.parametrize("root", [None, {}, True, "query"])
def test_non_query_root_rejected(root):
    dataset, _, _, _ = setup()
    with pytest.raises(ProducerProtocolError):
        compile_query(root, dataset)


@pytest.mark.parametrize("digest", [None, True, "F" * 64, "a" * 63, "g" * 64])
def test_invalid_read_digest_rejected(digest):
    _, query, _, _ = setup()
    with pytest.raises(ProducerProtocolError):
        compiler()(query, dataset_sha256=digest, output_kind=OutputKind.OPTIONS_BATCH)


def test_compiled_recipes_are_detached_from_query_objects_and_bind_scope():
    from datetime import date

    dataset, query, _, _ = setup()
    compiled = compile_query(query, dataset)
    again = compile_query(query, dataset)
    assert again == compiled
    narrower = replace(
        query,
        selection=replace(
            query.selection,
            scope=replace(
                query.selection.scope, window=DateWindow(date(2026, 10, 17), date(2026, 10, 17))
            ),
        ),
    )
    other = compile_query(narrower, dataset)
    assert all(
        a.population != b.population for a, b in zip(compiled.schedule.steps, other.schedule.steps)
    )
    original_bytes = compiled.bindings[1].request_json
    object.__setattr__(query.selection, "card_types", ("changed",))
    assert compiled == again and compiled.bindings[1].request_json == original_bytes
    assert json.loads(original_bytes)["query"]["selection"]["card_types"] == []


@pytest.mark.parametrize("change", ["limit", "after_value"])
def test_replay_rejects_foreign_page_request_even_with_same_population(change):
    dataset, query, _, _ = setup()
    original = compile_query(query, dataset, OutputKind.OPTIONS_SINGLE, dimension="card_types")
    other = compile_query(
        query,
        dataset,
        OutputKind.OPTIONS_SINGLE,
        dimension="card_types",
        **({"limit": 1} if change == "limit" else {"after_value": "A"}),
    )
    assert original.schedule.steps[1].population == other.schedule.steps[1].population
    with pytest.raises(ProducerProtocolError):
        replay_schedule(other.schedule, tuple(StepOutcome(s) for s in original.schedule.steps))
