"""S2A serial offline oracle: observe real old functions, never replace decisions.

Only synthetic fixtures. No schedule, arithmetic implementation, SQL or authority.
Patch lifetimes are synchronous/test-local and restore on every exit.
"""

from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import wraps
from hashlib import sha256
import inspect
from unittest.mock import patch

from cardbi.contracts.report_input import DateWindow, SnapshotContractError, _canonical

MAX_MONEY = Decimal("9" * 63 + ".99")
MAX_COUNT = 2**64 - 1


@dataclass(frozen=True)
class TraceResult:
    value: object
    events: tuple[dict, ...]
    error: str | None


def trace(work):
    """Delegate unchanged; capture first real contract code and bounded call order."""
    from cardbi.local_validation.dashboard import presentation as p, query_core as q
    from cardbi.local_validation.dashboard import table_projection as t
    from cardbi.contracts import report_metrics as rm
    from cardbi.metrics import calculations as calc

    recorded, merge_stack, chart_stack = [], [], []
    call = 0

    def emit(kind, phase, **detail):
        if len(recorded) >= 100_000:
            raise AssertionError("OFFLINE_TRACE_BOUND")
        recorded.append(dict(kind=kind, phase=phase, **detail))

    def population(cells):
        return tuple(c.cell_id for c in cells)

    def wrap(original, kind, describe):
        signature = inspect.signature(original)

        @wraps(original)
        def observed(*args, **kwargs):
            nonlocal call
            call += 1
            own = call
            try:
                bound = signature.bind(*args, **kwargs)
            except TypeError:
                return original(*args, **kwargs)  # Preserve original invalid-call behavior too.
            bound.apply_defaults()
            detail = describe(bound.arguments)
            emit(kind, "enter", call=own, **detail)
            if kind == "merge":
                merge_stack.append(dict(money=0, count=0, population=detail["population"]))
            if kind == "group_chart":
                chart_stack.append(detail["identity"])
            try:
                value = original(*args, **kwargs)
            except SnapshotContractError as error:
                emit(kind, "error", call=own, code=str(error.code), **detail)
                raise
            else:
                extra = {"order": tuple(g.key for g in value)} if kind == "group" else {}
                emit(kind, "exit", call=own, **detail, **extra)
                return value
            finally:
                if kind == "merge":
                    merge_stack.pop()
                if kind == "group_chart":
                    chart_stack.pop()

        return observed

    def method(name):
        def describe(values):
            result = dict(
                population=population(values["selected"] if name == "share" else values["cells"]),
                chart=chart_stack[-1] if chart_stack else None,
            )
            if name == "requested":
                result["requests"] = values["requests"]
            elif name == "metric":
                result.update(identity=values["identity"], currency=values["currency"])
            elif name == "values":
                result.update(
                    currencies=values["currencies"],
                    complete=values["complete"],
                    counts_only=values["counts_only"],
                )
            elif name == "share":
                result["base"] = population(values["base"])
            return result

        return describe

    def group_detail(values):
        cells, fields, rank = values["cells"], values["fields"], values["rank"]
        keys = {
            tuple(str(getattr(c.dimensions, f)) for f in fields)
            for c in cells
            if c.dimensions.transaction_type == "消费"
        }
        ordered = (
            sorted(keys, key=lambda k: int(k[0])) if fields == ("source_hour",) else sorted(keys)
        )
        return dict(fields=fields, rank=rank, raw=tuple(ordered), population=population(cells))

    def dto_detail(kind):
        def describe(values):
            return dict(
                name=kind.__name__,
                identity=next(
                    (
                        values[k]
                        for k in (
                            "module_id",
                            "table_id",
                            "chapter_id",
                            "chart_id",
                            "conclusion_id",
                            "metric_id",
                        )
                        if k in values
                    ),
                    None,
                ),
                labels=values.get("labels", ()),
            )

        return describe

    def money(original):
        signature = inspect.signature(original)

        @wraps(original)
        def observed(*args, **kwargs):
            try:
                bound = signature.bind(*args, **kwargs)
            except TypeError:
                return original(*args, **kwargs)
            bound.apply_defaults()
            amounts = bound.arguments["amounts"]
            if merge_stack:
                frame = merge_stack[-1]
                name = ("attempt_amount", "success_amount")[frame["money"]]
                frame["money"] += 1
                emit(
                    "primitive",
                    "enter",
                    name=name,
                    population=frame["population"],
                    operands=tuple(str(amount) for amount in amounts),
                )
            return original(*args, **kwargs)

        return observed

    original_count = rm._count
    count_signature = inspect.signature(original_count)

    @wraps(original_count)
    def count(*args, **kwargs):
        try:
            bound = count_signature.bind(*args, **kwargs)
        except TypeError:
            return original_count(*args, **kwargs)
        bound.apply_defaults()
        number = bound.arguments["value"]
        if merge_stack:
            frame = merge_stack[-1]
            name = ("success_count", "failed_count", "terminal_count")[frame["count"]]
            frame["count"] += 1
            emit("primitive", "enter", name=name, population=frame["population"], operand=number)
        return original_count(*args, **kwargs)

    patches = []

    def add(owner, name, kind, describe):
        patches.append((owner, name, wrap(getattr(owner, name), kind, describe)))

    for name in ("values", "requested", "metric", "share", "merged"):
        add(q._QueryMetrics, name, name, method(name))
    add(q, "_merge_grain", "merge", lambda a: dict(population=population(a["group"])))
    add(q, "evaluate_metrics", "engine", lambda a: dict(requests=a["requests"]))
    for name in ("_count_metric", "_money_value", "_money_total_value"):
        add(calc, name, "metric_gate", lambda a: dict(identity=a["metric_id"]))
    for owner in (q, p):
        add(owner, "prepare_query", "prepare", lambda a: {})
    add(
        q,
        "_prepared_options",
        "option_page",
        lambda a: dict(dimension=a["dimension"], limit=a["limit"]),
    )
    for owner in (t, p):
        add(owner, "group_cells", "group", group_detail)
    add(p, "_charts", "charts", lambda a: {})
    add(
        p,
        "_point",
        "point",
        lambda a: dict(identity=a["metric"].metric_id, currency=a["metric"].currency),
    )
    add(p, "_group_chart", "group_chart", lambda a: dict(identity=a["chart_id"]))
    for owner, names in (
        (
            t,
            (
                "DimensionRow",
                "DashboardTableRow",
                "MetricReference",
                "ModuleCapability",
                "ModuleView",
                "DashboardTable",
                "ChapterView",
            ),
        ),
        (p, ("MetricReference", "Conclusion", "ChartSeries", "ChartModel", "DashboardView")),
    ):
        for name in names:
            add(owner, name, "dto", dto_detail(getattr(owner, name)))
    patches.extend(((q, "sum_money", money(q.sum_money)), (rm, "_count", count)))
    value, error = None, None
    with ExitStack() as stack:
        for owner, name, replacement in patches:
            stack.enter_context(patch.object(owner, name, replacement))
        try:
            value = work()
        except SnapshotContractError as caught:
            error = str(caught.code)
    return TraceResult(value, tuple(recorded), error)


def split_cells(dimensions=None):
    """Actual individually validated cells; not a fabricated Dataset/member proof."""
    from cardbi.local_validation.dashboard.dataset_contracts import DashboardCell, content_digest
    from tests.unit.local_validation.dashboard.test_query import make_dataset

    dims = dimensions or make_dataset().cells[0].dimensions
    return tuple(
        DashboardCell(
            dims,
            label,
            "synthetic-v1",
            1,
            0,
            Decimal("1.00"),
            Decimal("1.00"),
            content_digest("cardbi.dashboard-cell.v1", (dims, label, "synthetic-v1")),
        )
        for label in ("low", "high")
    )


def failure_cells(mode):
    base = split_cells()

    def count_bad(cells):
        return (replace(cells[0], success_count=MAX_COUNT), cells[1])

    def money_bad(cells):
        return tuple(
            replace(c, attempt_amount=MAX_MONEY, success_amount=Decimal("0.00")) for c in cells
        )

    if mode == "same_money":
        return tuple(sorted(money_bad(count_bad(base)), key=lambda c: c.cell_id)), "INVALID_MONEY"
    if mode == "same_count":
        return tuple(sorted(count_bad(base), key=lambda c: c.cell_id)), "INVALID_COUNT"
    other = split_cells(replace(base[0].dimensions, merchant_id="different-grain"))
    first, second = sorted((base, other), key=lambda cells: min(c.cell_id for c in cells))
    return tuple(
        sorted((*count_bad(first), *money_bad(second)), key=lambda c: c.cell_id)
    ), "INVALID_COUNT"


def dataset(rows, *, comparison=False, buckets=(), early_days=()):
    """Small real FixedInputBundle -> real builder -> fully revalidated Dataset.

    Synthetic ODS identities/hashes only, never genuine source/publication authority.
    Each row is an explicit finite source-record descriptor, not an aggregate.
    """
    from cardbi.contracts.report_facts import FixedInputRow
    from cardbi.ingestion.card_order2.models import TransactionStatus
    from cardbi.local_validation.dashboard.dataset import build_dataset
    from cardbi.local_validation.dashboard.contracts import DashboardScope
    from cardbi.metrics.buckets import bucket_dependency
    from tests.helpers.local_validation import AUB
    from tests.unit.local_validation.test_report_builder import fixture, seal

    bundle = fixture(days=(15, 17) if comparison else (17,))[0]
    template = bundle.rows[0].record
    evidence, selected, fixed = [], [], []
    for old in bundle.evidence:
        unit = old.selection.batch_identity
        if unit.institution_id != AUB:
            continue
        records = []
        for index, descriptor in enumerate(rows):
            day = descriptor.get("day", 17)
            if day != unit.business_date.day:
                continue
            key = sha256(f"s2a-key:{index}".encode()).hexdigest()
            canonical = sha256(f"s2a-content:{index}".encode()).hexdigest()
            framed = bytearray()
            for part in ("cardbi.card-order2.row-version.v1", key, canonical):
                raw = part.encode()
                framed.extend(len(raw).to_bytes(8, "big"))
                framed.extend(raw)
            amount = descriptor.get("amount", Decimal("1.00"))
            records.append(
                replace(
                    template,
                    row_number=index + 1,
                    candidate_key_digest=key,
                    canonical_digest=canonical,
                    row_version_id=sha256(framed).hexdigest(),
                    institution_id=AUB,
                    first_observed_run_id=old.selection.run_id,
                    raw_sha256=old.selection.raw_sha256,
                    transaction_time_utc=datetime(2026, 10, day, 4, 0, tzinfo=UTC),
                    transaction_time_source_text=f"2026/10/{day} 12:00",
                    amount=amount,
                    amount_text=str(amount),
                    currency=descriptor.get("currency", "PHP"),
                    merchant_id=descriptor.get("merchant_id", f"merchant-{index}"),
                    card_type=descriptor.get("card_type", "Visa"),
                    payment_type_id=descriptor.get("payment_type_id", "pay"),
                    payment_channel_id="01",
                    status=TransactionStatus.SUCCESS,
                    transaction_type=descriptor.get("transaction_type", "消费"),
                )
            )
        selection = replace(
            old.selection,
            accepted_content_sha256=sha256(
                _canonical(sorted(r.canonical_digest for r in records))
            ).hexdigest(),
        )
        member = sha256(
            _canonical(
                dict(
                    domain="cardbi.report-members.v1",
                    input_version_id=selection.input_version_id,
                    row_version_ids=sorted(r.row_version_id for r in records),
                )
            )
        ).hexdigest()
        committed = (
            datetime(2026, 10, unit.business_date.day, 6, tzinfo=UTC)
            if unit.business_date.day in early_days
            else old.committed_at_utc
        )
        evidence.append(
            replace(
                old,
                selection=selection,
                committed_at_utc=committed,
                raw_count=len(records),
                parsed_count=len(records),
                accepted_count=len(records),
                duplicate_count=0,
                member_sha256=member,
            )
        )
        selected.append(selection)
        fixed.extend(
            FixedInputRow(r, selection, len(selected), committed, committed) for r in records
        )
    manifest = seal(
        replace(
            bundle.manifest,
            inputs=tuple(selected),
            dependencies=bundle.manifest.dependencies
            + tuple(bucket_dependency(b) for b in buckets),
        )
    )
    bundle = replace(bundle, manifest=manifest, evidence=tuple(evidence), rows=tuple(fixed))
    scope = DashboardScope(
        DateWindow(date(2026, 10, 17), date(2026, 10, 17)),
        DateWindow(date(2026, 10, 15), date(2026, 10, 15)) if comparison else None,
        (AUB,),
    )
    result = build_dataset(bundle, scope, "a" * 64, bucket_definitions=buckets)
    result.revalidate()
    return result
