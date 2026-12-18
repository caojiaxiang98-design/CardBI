"""Inactive staged VIEW compiler over explicit, bounded ordinary data.

Send one ViewReply for each yielded instruction. Rank packets resolve raw-key
score requests before winner expansion. Projection instructions suspend BEFORE
calling the existing DTO/formatting validators; chart instructions are compound
barriers running the existing _chart (including its conditional point/series
barriers). No SQL, cells, source authority, metric formulas or runtime consumer.

Population predicates include the query filters, window, failed/consumption
restriction and bucket subset. Digests only name the retained recipes. A trusted
adapter still owes complete category relations, exact predicates, ordered
per-grain structural witnesses and scalar/share packets. Predicate equality is
the only memo here: we do NOT infer equal source membership from equal totals,
nor claim old grain-memo trace parity for overlapping/differently named subsets.
This streaming protocol validates the current reply before advancing, not future
envelopes that have not arrived. It is not a whole-result integrity certificate.
"""

from collections.abc import Generator
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from types import ModuleType
from typing import Any, cast

from cardbi.contracts.report_input import (
    CapabilityState,
    DateWindow,
    DependencyVersion,
    SafeCode,
    _canonical,
    _wire,
)
from cardbi.contracts.report_metrics import BucketDefinition, MetricValue
from cardbi.contracts.report_models import ConclusionKind, CoverageResult
from cardbi.metrics.buckets import assign_bucket
from cardbi.metrics.calculations import unavailable
from cardbi.reporting.view_models import CHAPTER_LAYOUT
from . import presentation as p, table_projection as t
from .contracts import DashboardQuery, DashboardView, query_sha256
from .producer_outcomes import StepOutcome, StructuralOutcome, replay_schedule
from .producer_schedule import (
    EvaluationSchedule,
    EvaluationStep,
    Operation,
    OutputKind,
    PopulationKey,
    _digest,
    _invalid,
)
from .query_core import COUNT_IDS, MONEY_IDS, days


@dataclass(frozen=True, slots=True, repr=False)
class Population:
    window: DateWindow
    keys: tuple[tuple[str, str], ...] = ()
    consumption_only: bool = False
    failed_only: bool = False
    bucket: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class CategoryDomain:
    family: str
    keys: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True, repr=False)
class ViewMetadata:
    currencies: tuple[str, ...]
    coverage: CoverageResult
    cutoff_utc: datetime
    dependencies: tuple[DependencyVersion, ...]
    bucket_definitions: tuple[BucketDefinition, ...]
    dataset_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class ViewInstruction:
    step: EvaluationStep
    identity: str
    population: Population | None
    context_json: bytes
    requests: tuple[tuple[str, str | None], ...] = ()
    base: Population | None = None
    recipe: tuple[Any, ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class ViewReply:
    outcome: StepOutcome | StructuralOutcome
    packets: tuple[MetricValue, ...] = ()


def _validate(
    query: DashboardQuery, metadata: ViewMetadata, categories: tuple[CategoryDomain, ...]
) -> dict[str, tuple[tuple[str, ...], ...]]:
    if type(query) is not DashboardQuery or type(metadata) is not ViewMetadata:
        _invalid()
    query_sha256(query)
    _digest(metadata.dataset_sha256)
    if (
        type(metadata.currencies) is not tuple
        or len(metadata.currencies) > 100_000
        or any(type(c) is not str for c in metadata.currencies)
        or metadata.currencies != tuple(sorted(set(metadata.currencies)))
        or type(metadata.coverage) is not CoverageResult
        or type(metadata.dependencies) is not tuple
        or len(metadata.dependencies) > 32
        or any(type(d) is not DependencyVersion for d in metadata.dependencies)
        or type(metadata.bucket_definitions) is not tuple
        or len(metadata.bucket_definitions) > 8192
        or any(type(d) is not BucketDefinition for d in metadata.bucket_definitions)
        or sum(len(d.edges) for d in metadata.bucket_definitions) > 8192
        or type(categories) is not tuple
    ):
        _invalid()
    metadata.coverage.__post_init__()
    for definition in metadata.bucket_definitions:
        definition.__post_init__()
    fields = {**t.GROUP_FIELDS, "currency-amount-buckets": ("currency", "bucket_label")}
    result = {}
    for domain in categories:
        if (
            type(domain) is not CategoryDomain
            or type(domain.family) is not str
            or domain.family not in fields
            or domain.family in result
            or type(domain.keys) is not tuple
            or len(domain.keys) > 100_000
        ):
            _invalid()
        for key in domain.keys:
            if (
                type(key) is not tuple
                or len(key) != len(fields[domain.family])
                or any(type(k) is not str or len(k) > 255 for k in key)
            ):
                _invalid()
        if domain.keys != tuple(sorted(set(domain.keys))):
            _invalid()
        # Shape only. Display-label acceptance belongs to the selected DTO barrier.
        if domain.family == "source-hour" and any(
            key[0] not in tuple(str(h) for h in range(24)) for key in domain.keys
        ):
            _invalid()
        result[domain.family] = domain.keys
    if set(result) != set(fields):
        _invalid()
    return result


def compile_view_schedule(
    query: DashboardQuery,
    metadata: ViewMetadata,
    categories: tuple[CategoryDomain, ...],
) -> Generator[ViewInstruction, ViewReply, DashboardView]:
    """Compile lazily; send ordinary metric/ranking packets or ordered failures.

    PREPARE's supplied outcome still owes authenticated dataset/receipt, scope
    and DIMENSIONS known-selection checks. Metadata is not evidence of these.
    No numeric packet is inspected until its original operation is reached.
    Successful replies alone advance to the next operation/real DTO barrier.
    """
    domains = _validate(query, metadata, categories)
    scope, coverage = query.selection.scope, metadata.coverage
    currencies = metadata.currencies
    context = _canonical(_wire((query, metadata, categories)))
    context_digest = sha256(context).hexdigest()
    ordinal = 0
    structured: set[Population] = set()

    def emit(
        operation: Operation,
        identity: str,
        population: Population | None = None,
        requests: tuple[tuple[str, str | None], ...] = (),
        base: Population | None = None,
        recipe: tuple[Any, ...] = (),
    ) -> Generator[ViewInstruction, ViewReply, tuple[MetricValue, ...]]:
        nonlocal ordinal
        popkey = (
            None
            if population is None
            else PopulationKey(context_digest, sha256(_canonical(_wire(population))).hexdigest())
        )
        step = EvaluationStep(
            ordinal,
            operation,
            sha256(
                _canonical(
                    _wire((context_digest, operation, identity, population, requests, base, recipe))
                )
            ).hexdigest(),
            popkey,
        )
        ordinal += 1
        reply = yield ViewInstruction(step, identity, population, context, requests, base, recipe)
        if (
            type(reply) is not ViewReply
            or type(reply.outcome) not in (StepOutcome, StructuralOutcome)
            or reply.outcome.step != step
            or type(reply.packets) is not tuple
        ):
            _invalid()
        expected = (("dimension.share", None),) if operation is Operation.SHARE else requests
        failed = (
            bool(reply.outcome.failures)
            if isinstance(reply.outcome, StructuralOutcome)
            else reply.outcome.code is not None
        )
        if len(reply.packets) != (0 if failed else len(expected)):
            _invalid()
        # Reuse the accepted structural primitive/grain ordering and safe-code protocol.
        local = replace(step, ordinal=0)
        replay_schedule(
            EvaluationSchedule(OutputKind.VIEW, (local,)), (replace(reply.outcome, step=local),)
        )
        for packet, (identity, currency) in zip(reply.packets, expected, strict=True):
            if (
                type(packet) is not MetricValue
                or packet.metric_id != identity
                or packet.currency != currency
            ):
                _invalid()
            packet.__post_init__()
        return reply.packets

    def structural(population: Population) -> Generator[ViewInstruction, ViewReply, None]:
        if population not in structured:
            yield from emit(Operation.STRUCTURAL, "merge", population)
            structured.add(population)

    def request(
        population: Population,
        requests: tuple[tuple[str, str | None], ...],
        identity: str,
        operation: Operation = Operation.METRIC,
    ) -> Generator[ViewInstruction, ViewReply, tuple[MetricValue, ...]]:
        yield from structural(population)
        return (yield from emit(operation, identity, population, requests))

    def values(
        population: Population,
        cs: tuple[str, ...],
        identity: str,
        complete: bool = True,
        counts_only: bool = False,
    ) -> Generator[ViewInstruction, ViewReply, tuple[MetricValue, ...]]:
        if not complete:
            return tuple(unavailable(m, SafeCode.COVERAGE_INCOMPLETE) for m in COUNT_IDS) + tuple(
                unavailable(m, SafeCode.COVERAGE_INCOMPLETE, currency=c)
                for m in MONEY_IDS
                for c in (cs or (None,))
            )
        requests = tuple((m, None) for m in COUNT_IDS) + (
            () if counts_only else tuple((m, c) for m in MONEY_IDS for c in cs)
        )
        packets = yield from request(population, requests, identity)
        return packets + (
            tuple(unavailable(m) for m in MONEY_IDS) if not cs and not counts_only else ()
        )

    def dto(
        operation: Operation, owner: ModuleType, name: str, *args: Any
    ) -> Generator[ViewInstruction, ViewReply, Any]:
        yield from emit(operation, name, recipe=(name, args))
        return getattr(owner, name)(*args)

    current = Population(scope.window)

    def groups(
        family: str, rank: str | None = None, limit: int | None = None
    ) -> Generator[ViewInstruction, ViewReply, tuple[tuple[tuple[str, ...], Population], ...]]:
        fields = t.GROUP_FIELDS[family]
        keys = sorted(
            domains[family], key=(lambda k: int(k[0])) if family == "source-hour" else None
        )
        populations = {
            key: Population(
                scope.window,
                tuple(zip(fields, key, strict=True)),
                True,
                family == "raw-failure-code",
            )
            for key in keys
        }
        if rank:
            scores = {}
            for key in keys:
                (packet,) = yield from request(
                    populations[key], ((rank, None),), family, Operation.RANK_SCORE
                )
                if type(packet.value) is not int:
                    _invalid()
                scores[key] = packet.value
            keys.sort(key=lambda key: -scores[key])
        return tuple((key, populations[key]) for key in (keys if limit is None else keys[:limit]))

    definitions = metadata.bucket_definitions
    eligible = tuple(d for d in definitions if d.currency in currencies)
    bucket_reason = (
        SafeCode.BUCKET_UNAPPROVED
        if not eligible
        else SafeCode.LIMIT_EXCEEDED
        if sum(len(d.edges) for d in eligible) > 100
        else None
    )

    yield from emit(Operation.PREPARE, "prepare")
    kpis = yield from values(current, currencies, "kpis", coverage.current_complete)
    chapters, tables = [], []
    for chapter_id, title, names in CHAPTER_LAYOUT:
        modules = []
        for name in names:
            reason = (
                SafeCode.COVERAGE_INCOMPLETE
                if not coverage.current_complete
                else SafeCode.COMPARISON_INCOMPLETE
                if name in ("period-comparison", "business-shape")
                and not coverage.comparison_complete
                else SafeCode.OBSERVATION_INCOMPLETE
                if name == "daily" and not coverage.continuous
                else bucket_reason
                if name == "currency-amount-buckets"
                else t.UNSUPPORTED.get(name)
            )
            if reason is not None:
                capability = yield from dto(
                    Operation.CAPABILITY,
                    t,
                    "ModuleCapability",
                    name,
                    CapabilityState.UNAVAILABLE,
                    (reason.value,),
                    (),
                )
                modules.append(
                    (yield from dto(Operation.MODULE, t, "ModuleView", name, capability, (), ()))
                )
                continue
            top_n, truncated = None, False
            plans: list[tuple[Population, tuple[str, ...], tuple[str, ...]]] = []
            fields: tuple[str, ...]
            if name == "daily":
                fields = ("business_date",)
                plans = [
                    (Population(DateWindow(day, day)), (day.isoformat(),), currencies)
                    for day in days(scope.window)
                ]
            elif name in ("period-comparison", "business-shape"):
                if scope.comparison_window is None:
                    _invalid()
                fields = ("period",)
                plans = [
                    (Population(scope.comparison_window), ("对比期",), currencies),
                    (current, ("当前期",), currencies),
                ]
            elif name == "currency-amount-buckets":
                fields = ("currency", "bucket_label")
                for definition in eligible:
                    for edge in definition.edges:
                        key = (definition.currency, assign_bucket(edge, definition))
                        if key in domains[name]:
                            plans.append(
                                (
                                    Population(
                                        scope.window, (("currency", key[0]),), True, bucket=key[1]
                                    ),
                                    key,
                                    (key[0],),
                                )
                            )
            elif name in t.GROUP_FIELDS:
                fields = t.GROUP_FIELDS[name]
                top_n = 10 if name in t.RANKED_TOP10 else None if name == "source-hour" else 100
                ranked = yield from groups(
                    name,
                    p.FAILED if name == "raw-failure-code" else p.COUNT if top_n else None,
                    top_n,
                )
                truncated = top_n is not None and len(domains[name]) > top_n
                plans = [(pop, key, currencies) for key, pop in ranked]
            else:
                fields = ("period",)
                plans = [(current, ("当前期",), currencies)]
            rows, table_rows = [], []
            counts_only = False
            for population, labels, cs in plans:
                wide = len(COUNT_IDS) + 2 * len(cs) > 64
                metrics = yield from values(population, () if wide else cs, "row", counts_only=wide)
                counts_only |= wide
                rows.append(
                    (
                        yield from dto(
                            Operation.DIMENSION_ROW,
                            t,
                            "DimensionRow",
                            population.window,
                            (),
                            None,
                            metrics,
                        )
                    )
                )
                table_rows.append(
                    (
                        yield from dto(
                            Operation.TABLE_ROW,
                            t,
                            "DashboardTableRow",
                            population.window,
                            labels,
                            metrics,
                        )
                    )
                )
            refs = []
            for metric_id, version in sorted(
                {(m.metric_id, m.version) for row in rows for m in row.metrics}
            ):
                refs.append(
                    (
                        yield from dto(
                            Operation.METRIC_REFERENCE, t, "MetricReference", metric_id, version
                        )
                    )
                )
            reasons = []
            if name == "source-hour":
                reasons.append(SafeCode.TIMEZONE_UNCONFIRMED.value)
            elif name in ("bin6", "raw-failure-code"):
                reasons.append(SafeCode.MAPPING_UNAVAILABLE.value)
            elif name == "currency-amount-buckets" and any(
                c not in {d.currency for d in definitions} for c in currencies
            ):
                reasons.append(SafeCode.BUCKET_UNAPPROVED.value)
            if truncated or counts_only:
                reasons.append(SafeCode.LIMIT_EXCEEDED.value)
            capability = yield from dto(
                Operation.CAPABILITY,
                t,
                "ModuleCapability",
                name,
                CapabilityState.DEGRADED if reasons else CapabilityState.AVAILABLE,
                tuple(reasons),
                (),
            )
            modules.append(
                (
                    yield from dto(
                        Operation.MODULE,
                        t,
                        "ModuleView",
                        name,
                        capability,
                        tuple(refs),
                        tuple(rows),
                    )
                )
            )
            suffix = f"-top-{top_n}" if top_n is not None else ""
            suffix += "-counts-only" if counts_only else ""
            tables.append(
                (
                    yield from dto(
                        Operation.TABLE,
                        t,
                        "DashboardTable",
                        name + suffix,
                        name,
                        fields,
                        tuple(table_rows),
                    )
                )
            )
        chapters.append(
            (yield from dto(Operation.CHAPTER, t, "ChapterView", chapter_id, title, tuple(modules)))
        )
    refs = []
    for metric in kpis:
        if (
            metric.metric_id in (p.COUNT, p.RATE)
            and metric.state is not CapabilityState.UNAVAILABLE
        ):
            refs.append(
                (
                    yield from dto(
                        Operation.METRIC_REFERENCE,
                        p,
                        "MetricReference",
                        metric.metric_id,
                        metric.version,
                    )
                )
            )
    conclusions: tuple[Any, ...] = ()
    if refs:
        conclusions = (
            (
                yield from dto(
                    Operation.CONCLUSION,
                    p,
                    "Conclusion",
                    "observed-consumption-summary",
                    ConclusionKind.FACT,
                    tuple(refs),
                    scope.window,
                    coverage.reason_codes,
                )
            ),
        )

    def chart(
        identity: str,
        kind: str,
        grouped: tuple[tuple[str, Population], ...],
        metric: str,
        money: bool = False,
        reasons: tuple[str, ...] = (),
    ) -> Generator[ViewInstruction, ViewReply, Any]:
        series = []
        for currency in currencies if money else (None,):
            packets = []
            for _, population in grouped:
                (packet,) = yield from request(population, ((metric, currency),), identity)
                packets.append(packet)
            series.append((f"成功金额 {currency}" if money else metric, tuple(packets)))
        yield from emit(Operation.CHART, identity, recipe=(kind, grouped, tuple(series), reasons))
        return p._chart(
            identity, kind, tuple(label for label, _ in grouped), tuple(series), reasons
        )

    def missing(
        identity: str, kind: str, reason: SafeCode
    ) -> Generator[ViewInstruction, ViewReply, Any]:
        yield from emit(Operation.CHART, identity, recipe=(kind, reason))
        return p._missing(identity, kind, reason)

    def chart_labels(
        grouped: tuple[tuple[tuple[str, ...], Population], ...],
    ) -> tuple[tuple[str, Population], ...]:
        return tuple(
            ((label if len(label := " / ".join(key)) <= 255 else label[:254] + "…"), pop)
            for key, pop in grouped
        )

    brands = chart_labels((yield from groups("card-brand")))
    merchants = chart_labels((yield from groups("merchant", p.COUNT, 10)))
    bins = chart_labels((yield from groups("bin6", p.COUNT, 10)))
    failures = chart_labels((yield from groups("raw-failure-code")))
    models = {}
    if coverage.continuous:
        daily = tuple(
            (day.isoformat(), Population(DateWindow(day, day))) for day in days(scope.window)
        )
        models["chartDay"] = yield from chart("chartDay", "line", daily, p.COUNT)
    else:
        models["chartDay"] = yield from missing("chartDay", "line", SafeCode.OBSERVATION_INCOMPLETE)
    if coverage.current_complete and coverage.comparison_complete and scope.comparison_window:
        periods = (("对比期", Population(scope.comparison_window)), ("当前期", current))
        models["chartHistAmt"] = yield from chart(
            "chartHistAmt", "bar", periods, p.SUCCESS_AMOUNT, True
        )
        models["chartHistRate"] = yield from chart("chartHistRate", "bar", periods, p.RATE)
    else:
        for name in ("chartHistAmt", "chartHistRate"):
            models[name] = yield from missing(name, "bar", SafeCode.COMPARISON_INCOMPLETE)
    models["chartGrpAmt"] = yield from chart("chartGrpAmt", "bar", brands, p.SUCCESS_AMOUNT, True)
    shares = []
    for _, population in brands:
        yield from structural(population)
        yield from structural(current)
        (packet,) = yield from emit(Operation.SHARE, "chartGrpPie", population, base=current)
        shares.append(packet)
    yield from emit(Operation.CHART, "chartGrpPie", recipe=(brands, tuple(shares)))
    models["chartGrpPie"] = p._chart(
        "chartGrpPie",
        "pie",
        tuple(label for label, _ in brands),
        (("消费笔数占比 %", tuple(shares)),),
    )
    models["chartGrpRate"] = yield from chart("chartGrpRate", "bar", brands, p.RATE)
    models["chartMerch"] = yield from chart("chartMerch", "bar", merchants, p.SUCCESS_AMOUNT, True)
    mapping = (SafeCode.MAPPING_UNAVAILABLE.value,)
    models["chartCountry"] = yield from chart("chartCountry", "bar", bins, p.COUNT, reasons=mapping)
    for name in ("chartIssuer", "chartIssuerAvg", "chartIssuerHour"):
        models[name] = yield from missing(name, "bar", SafeCode.MAPPING_UNAVAILABLE)
    models["chartFailPie"] = yield from chart(
        "chartFailPie", "pie", failures, p.FAILED, reasons=mapping
    )
    failures = chart_labels((yield from groups("raw-failure-code", p.FAILED, 10)))
    models["chartFailBar"] = yield from chart(
        "chartFailBar", "bar", failures, p.FAILED, reasons=mapping
    )
    hours = tuple(
        (f"{h:02}:00", Population(scope.window, (("source_hour", str(h)),))) for h in range(24)
    )
    models["chartHour"] = yield from chart(
        "chartHour", "bar", hours, p.COUNT, reasons=(SafeCode.TIMEZONE_UNCONFIRMED.value,)
    )
    bucket_groups = []
    absent = False
    by_currency = {d.currency: d for d in definitions}
    if bucket_reason is not SafeCode.LIMIT_EXCEEDED:
        for currency in currencies:
            bucket_definition = by_currency.get(currency)
            if bucket_definition is None:
                absent = True
                continue
            for edge in bucket_definition.edges:
                label = assign_bucket(edge, bucket_definition)
                bucket_groups.append(
                    (
                        f"{currency} {label}",
                        Population(scope.window, (("currency", currency),), bucket=label),
                    )
                )
    models["chartAmtBucket"] = yield from chart(
        "chartAmtBucket",
        "bar",
        tuple(bucket_groups),
        "consumption.success_count",
        reasons=(SafeCode.BUCKET_UNAPPROVED.value,) if absent else (),
    )
    if bucket_reason is not None:
        models["chartAmtBucket"] = yield from missing("chartAmtBucket", "bar", bucket_reason)
    if not coverage.current_complete:
        for name in p.CHART_IDS:
            models[name] = yield from missing(name, models[name].kind, SafeCode.COVERAGE_INCOMPLETE)
    return cast(
        DashboardView,
        (
            yield from dto(
                Operation.VIEW,
                p,
                "DashboardView",
                query.snapshot_id,
                metadata.dataset_sha256,
                query_sha256(query),
                scope,
                coverage,
                metadata.cutoff_utc,
                tuple(d for d in metadata.dependencies if d.kind.startswith("metric:")),
                kpis,
                tuple(chapters),
                tuple(models[name] for name in p.CHART_IDS),
                conclusions,
                tuple(tables),
            )
        ),
    )
