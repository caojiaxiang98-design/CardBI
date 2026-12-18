"""S3 descriptor arithmetic only; supplied sizes confer no source authority."""

from dataclasses import replace
import importlib
import importlib.util

import pytest


def api():
    name = "cardbi.local_validation.dashboard.producer_budget"
    assert importlib.util.find_spec(name), "S3 operational meter missing"
    return importlib.import_module(name)


def limits(**changes):
    m = api()
    return replace(
        m.BudgetLimits(
            logical_records=100_000,
            scalar_fields=1_000_000,
            physical_rows=100_000,
            sentinel_rows=100,
            encoded_bytes=10_000_000,
            public_points=1_000_000,
            public_bytes=10_000_000,
            projection_barriers=100_000,
            body_commands=192,
            direct_commands=240,
            cleanup_commands=48,
            provider_commands=16,
            total_commands=256,
        ),
        **changes,
    )


def descriptor(**changes):
    m = api()
    return replace(
        m.OutputDescriptor(
            context="current:filters:bucket-A",
            family="brand.components",
            axes=(3,),
            scalar_fields_per_record=2,
            record_bytes=10,
            framing_bytes=2,
            separator_bytes=1,
            physical_rows=3,
            sentinel_rows=1,
        ),
        **changes,
    )


def test_separate_logical_scalars_rows_sentinels_and_framed_bytes():
    m = api()
    shape = m.describe_output_plan((descriptor(physical_rows=1),))
    assert shape == m.OutputShape(3, 6, 1, 1, 34, 0, 0, 0)


@pytest.mark.parametrize(
    "field",
    [
        "logical_records",
        "scalar_fields",
        "physical_rows",
        "sentinel_rows",
        "encoded_bytes",
        "public_points",
        "public_bytes",
        "projection_barriers",
    ],
)
@pytest.mark.parametrize("amount,fits", [(9, True), (10, True), (11, False)])
def test_each_budget_boundary(field, amount, fits):
    m = api()
    shape = replace(m.OutputShape(), **{field: amount})
    result = m.check_plan_budget(shape, limits(**{field: 10}))
    assert isinstance(result, m.Fits if fits else m.PlanNotAdmissible)
    if not fits:
        assert result.exceeded == (field,)
        assert not isinstance(result, Exception)


def test_cumulative_complete_families_exceed_cell_envelope_without_packing_escape():
    m = api()
    shape = m.describe_output_plan(
        (
            descriptor(family="brand.keys", axes=(50_001,), physical_rows=50_001),
            descriptor(family="failure.keys", axes=(50_001,), physical_rows=0),
        )
    )
    assert shape.logical_records == 100_002
    assert shape.physical_rows == 50_001
    assert m.check_plan_budget(shape, limits()).exceeded == ("logical_records",)


def test_sparse_presence_does_not_make_dense_cross_currency_output_free():
    m = api()
    shape = m.describe_output_plan(
        (
            descriptor(family="presence", axes=(30,), physical_rows=30),
            descriptor(
                family="chart.points",
                kind=m.DescriptorKind.PUBLIC,
                axes=(100, 30),
                record_bytes=100,
                physical_rows=0,
                sentinel_rows=0,
                scalar_fields_per_record=0,
            ),
        )
    )
    assert (shape.logical_records, shape.public_points, shape.public_bytes) == (30, 3000, 303001)
    assert m.check_plan_budget(shape, limits(public_bytes=303000)).exceeded == ("public_bytes",)


def test_selected_masks_29_30_spines_flags_and_seven_pages_are_explicit():
    m = api()
    shape = m.describe_output_plan(
        (
            descriptor(family="selection.flags", axes=(700,)),
            descriptor(family="option.pages", axes=(7, 101)),
            descriptor(family="selected100.money", axes=(100, 29), scalar_fields_per_record=2),
            descriptor(family="selected10.money", axes=(10, 30), scalar_fields_per_record=0),
            descriptor(family="hour.spine", axes=(24,)),
            descriptor(
                family="row.barriers",
                kind=m.DescriptorKind.BARRIER,
                axes=(110,),
                physical_rows=0,
                sentinel_rows=0,
                scalar_fields_per_record=0,
            ),
        )
    )
    assert shape.logical_records == 4631
    assert shape.scalar_fields == 8662
    assert shape.projection_barriers == 110


def test_contexts_do_not_alias_and_duplicate_descriptors_are_rejected():
    m = api()
    a = descriptor()
    assert (
        m.describe_output_plan((a, replace(a, context="comparison:bucket-B"))).logical_records == 6
    )
    with pytest.raises(m.BudgetProtocolError):
        m.describe_output_plan((a, a))


@pytest.mark.parametrize("bad", [-1, True, False, 1.0, "1", 2**64])
def test_malformed_units_fail_closed(bad):
    m = api()
    for build in (
        lambda: descriptor(axes=(bad,)),
        lambda: descriptor(record_bytes=bad),
        lambda: replace(m.OutputShape(), logical_records=bad),
        lambda: limits(encoded_bytes=bad),
        lambda: m.CommandCounts(body=bad),
    ):
        with pytest.raises(m.BudgetProtocolError):
            build()


def test_limits_positive_and_cannot_expand_b003_command_envelope():
    m = api()
    for field in limits().__dataclass_fields__:
        with pytest.raises(m.BudgetProtocolError):
            limits(**{field: 0})
    for field, value in (
        ("body_commands", 193),
        ("direct_commands", 241),
        ("cleanup_commands", 49),
        ("provider_commands", 17),
        ("total_commands", 257),
    ):
        with pytest.raises(m.BudgetProtocolError):
            limits(**{field: value})


def test_arithmetic_overflow_is_protocol_failure_before_expansion():
    m = api()
    for descriptors in (
        (descriptor(axes=(2**63, 2)),),
        (descriptor(axes=(2**63,), record_bytes=3),),
        (
            descriptor(axes=(2**63,), record_bytes=0, separator_bytes=0),
            descriptor(family="other", axes=(2**63,), record_bytes=0, separator_bytes=0),
        ),
    ):
        with pytest.raises(m.BudgetProtocolError):
            m.describe_output_plan(descriptors)


@pytest.mark.parametrize("text", ["商户0001", '"\\\n\t\b\f\r\x00', "💳", "x" * 255])
def test_json_string_bytes_match_dashboard_serializer(text):
    m = api()
    from cardbi.local_validation.contracts import LocalMerchantKey
    from cardbi.local_validation.dashboard.serialization import to_json

    # Exact canonical object framing, key quotes, colon, comma, and value quotes.
    value = LocalMerchantKey("AUB", "0001")
    assert len(to_json(value)) == 1 + 16 + 1 + 5 + 1 + 13 + 1 + 6 + 1
    import json

    assert m.json_string_bytes(text) == len(json.dumps(text, ensure_ascii=False).encode("utf-8"))
    assert m.json_string_bytes(value.merchant_id) == 6


def test_empty_descriptor_has_only_framing_and_invalid_unicode_rejected():
    m = api()
    assert m.describe_output_plan((descriptor(axes=(0, 30)),)).encoded_bytes == 2
    with pytest.raises(m.BudgetProtocolError):
        m.json_string_bytes("\ud800")


def test_exact_chart_series_recipe_matches_old_json_with_null_and_decimal_points():
    m = api()
    from cardbi.local_validation.dashboard.contracts import ChartSeries
    from cardbi.local_validation.dashboard.serialization import to_json

    series = ChartSeries("s1", '商户"\\\n💳', "money", "v1", "USD", ("0", "1.25", None))
    scalar_pairs = (
        ("series_id", "s1"),
        ("label", '商户"\\\n💳'),
        ("metric_id", "money"),
        ("metric_version", "v1"),
        ("currency", "USD"),
        ("version", "cardbi.dashboard.v1"),
    )
    # Seven fields, six commas, object braces, quoted key + colon + JSON array.
    recipe_bytes = (
        2
        + 6
        + sum(
            m.json_string_bytes(key) + 1 + m.json_string_bytes(value) for key, value in scalar_pairs
        )
        + m.json_string_bytes("points")
        + 1
        + len(b'["0","1.25",null]')
    )
    shape = m.describe_output_plan(
        (
            descriptor(
                kind=m.DescriptorKind.PUBLIC,
                axes=(1,),
                scalar_fields_per_record=0,
                physical_rows=0,
                sentinel_rows=0,
                record_bytes=recipe_bytes,
                framing_bytes=0,
                separator_bytes=0,
            ),
        )
    )
    assert shape.public_bytes == len(to_json(series))


def test_no_frontend_two_mib_ceiling_or_silent_currency_omission():
    m = api()
    shape = m.describe_output_plan(
        (
            descriptor(
                kind=m.DescriptorKind.PUBLIC,
                axes=(100_001, 30),
                scalar_fields_per_record=0,
                physical_rows=0,
                sentinel_rows=0,
                record_bytes=1,
            ),
        )
    )
    assert shape.public_points == 3_000_030
    assert shape.public_bytes == 6_000_061
    assert isinstance(m.check_plan_budget(shape, limits(public_points=3_000_030)), m.Fits)


def test_huge_compact_product_is_rejected_before_any_cartesian_materialization():
    m = api()
    shape = m.describe_output_plan(
        (
            descriptor(
                axes=(1_000_000_000, 1_000_000_000),
                scalar_fields_per_record=0,
                record_bytes=0,
                framing_bytes=0,
                separator_bytes=0,
            ),
        )
    )
    assert shape.logical_records == 10**18
    assert isinstance(m.check_plan_budget(shape, limits()), m.PlanNotAdmissible)


def test_reservation_reconciles_exact_identity_units_and_sentinel_before_finish():
    m = api()
    ledger = m.BudgetLedger(limits())
    shape = m.describe_output_plan((descriptor(),))
    reservation = ledger.reserve("body", shape)
    assert isinstance(reservation, m.Reservation)
    with pytest.raises(m.BudgetProtocolError):
        ledger.finish()
    for field in shape.__dataclass_fields__:
        with pytest.raises(m.BudgetProtocolError):
            ledger.observe(reservation, replace(shape, **{field: getattr(shape, field) + 1}))
    other = m.BudgetLedger(limits())
    with pytest.raises(m.BudgetProtocolError):
        other.observe(reservation, shape)
    with pytest.raises(m.BudgetProtocolError):
        ledger.observe(replace(reservation), shape)
    ledger.observe(reservation, shape)
    assert ledger.finish() == shape
    with pytest.raises(m.BudgetProtocolError):
        ledger.observe(reservation, shape)


def test_rejection_precedes_stream_allocation_and_does_not_consume_capacity():
    m = api()
    ledger = m.BudgetLedger(limits(logical_records=3))
    allocated = []

    def stage(shape):
        result = ledger.reserve("body", shape)
        if isinstance(result, m.PlanNotAdmissible):
            return result
        allocated.append("opened stream / flattened tape")
        ledger.observe(result, shape)
        return result

    assert isinstance(stage(m.OutputShape(logical_records=4)), m.PlanNotAdmissible)
    assert allocated == []
    stage(m.OutputShape(logical_records=3))
    assert isinstance(stage(m.OutputShape(logical_records=1)), m.PlanNotAdmissible)
    assert len(allocated) == 1
    assert ledger.finish().logical_records == 3


@pytest.mark.parametrize(
    "kind,field,cap",
    [
        ("body", "body_commands", 192),
        ("setup", "body_commands", 192),
        ("diagnostics", "body_commands", 192),
        ("cleanup", "cleanup_commands", 48),
        ("provider", "provider_commands", 16),
    ],
)
def test_command_boundaries_and_no_hidden_allowance(kind, field, cap):
    m = api()
    ledger = m.BudgetLedger(limits())
    for _ in range(cap):
        reservation = ledger.reserve(kind, m.OutputShape())
        assert isinstance(reservation, m.Reservation)
        ledger.observe(reservation, m.OutputShape())
    assert field in ledger.reserve(kind, m.OutputShape()).exceeded


def test_total_direct_and_cleanup_reserves_are_independent():
    m = api()
    counts = m.CommandCounts(body=180, setup=8, diagnostics=4, cleanup=48, provider=16)
    assert isinstance(m.check_plan_budget(m.OutputShape(), limits(), counts), m.Fits)
    assert (
        "total_commands"
        in m.check_plan_budget(m.OutputShape(), limits(), replace(counts, provider=17)).exceeded
    )
    assert (
        "direct_commands"
        in m.check_plan_budget(m.OutputShape(), limits(), replace(counts, diagnostics=5)).exceeded
    )


@pytest.mark.parametrize(
    "field",
    [
        "body_commands",
        "direct_commands",
        "cleanup_commands",
        "provider_commands",
        "total_commands",
    ],
)
@pytest.mark.parametrize("amount,fits", [(9, True), (10, True), (11, False)])
def test_each_command_budget_minus_one_exact_plus_one(field, amount, fits):
    m = api()
    counts = {
        "body_commands": m.CommandCounts(body=amount),
        "direct_commands": m.CommandCounts(body=5, cleanup=amount - 5),
        "cleanup_commands": m.CommandCounts(cleanup=amount),
        "provider_commands": m.CommandCounts(provider=amount),
        "total_commands": m.CommandCounts(body=5, cleanup=3, provider=amount - 8),
    }[field]
    result = m.check_plan_budget(m.OutputShape(), limits(**{field: 10}), counts)
    assert isinstance(result, m.Fits if fits else m.PlanNotAdmissible)
    if not fits:
        assert result.exceeded == (field,)


def test_cleanup_consumes_direct_and_provider_has_only_reserved_tail():
    m = api()
    assert isinstance(
        m.check_plan_budget(
            m.OutputShape(), limits(), m.CommandCounts(body=192, cleanup=48, provider=16)
        ),
        m.Fits,
    )
    result = m.check_plan_budget(
        m.OutputShape(), limits(), m.CommandCounts(body=192, setup=1, cleanup=48)
    )
    assert result.exceeded == ("body_commands", "direct_commands")


def test_no_authority_or_public_contract_result_from_supplied_descriptor():
    m = api()
    result = m.check_plan_budget(m.describe_output_plan((descriptor(),)), limits())
    assert isinstance(result, m.Fits)
    with pytest.raises(TypeError):
        m.OutputDescriptor(context="x", family="x", axes=(1,), verified=True)
    with pytest.raises(m.BudgetProtocolError):
        m.describe_output_plan(iter((descriptor(),)))
    with pytest.raises(m.BudgetProtocolError):
        m.BudgetLedger(limits()).reserve("unknown", m.OutputShape())
