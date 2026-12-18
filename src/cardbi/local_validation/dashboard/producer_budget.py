"""Unwired S3 operational arithmetic over ordinary caller-supplied descriptors.

No schedule compiler, source binding, SQL precision/scan proof, deadline proof,
public acceptance rule or authority is supplied here. Fits means only that the
declared units fit the explicitly supplied limits. A later trusted adapter must
establish completeness, exact serialization recipes and any immutable-success
deduplication. Do not route public requests here to introduce a new refusal.
"""

from dataclasses import dataclass, fields
from enum import StrEnum
from typing import NoReturn


_MAX_UNIT = 2**64 - 1


class BudgetProtocolError(ValueError):
    """Malformed or inconsistent internal accounting, never a public error."""

    def __init__(self) -> None:
        super().__init__("INVALID_BUDGET_PROTOCOL")


def _invalid() -> NoReturn:
    raise BudgetProtocolError() from None


def _unit(value: int, *, positive: bool = False) -> int:
    if type(value) is not int or not (int(positive) <= value <= _MAX_UNIT):
        _invalid()
    return value


def _add(a: int, b: int) -> int:
    return _unit(a + b)


def _mul(a: int, b: int) -> int:
    return _unit(a * b)


def _name(value: str) -> None:
    if type(value) is not str or not value or len(value) > 1024:
        _invalid()


class DescriptorKind(StrEnum):
    INTERNAL = "internal"
    PUBLIC = "public"
    BARRIER = "barrier"


@dataclass(frozen=True, slots=True)
class OutputDescriptor:
    """One disjoint family in one exact declared population/phase context.

    axes multiply to the number of logical entries, irrespective of SQL packing.
    scalar_fields_per_record counts all requested scalar columns separately.
    record_bytes is the exact encoded size of one repeated entry, including its
    own keys/labels/values/quotes. Split variable-size entries into separate size
    classes (distinct family identities); do not substitute an average. Framing
    and separators account for arrays/objects/commas at this boundary. Internal
    bytes include sentinel payload/framing where applicable. Public and barrier
    descriptors count their own bytes separately from transferred internal rows.

    Physical producing rows and sentinel rows are explicit, independent counts;
    neither certifies scan work. Root families describe transferred chunk
    summaries, not hypothetical full leaf transfers. Metadata, diagnostics,
    keys, presence, spines and staged dependencies must be explicit families.
    No automatic aliasing or deduplication is performed, even across successes.
    """

    context: str
    family: str
    axes: tuple[int, ...]
    scalar_fields_per_record: int = 0
    record_bytes: int = 0
    framing_bytes: int = 0
    separator_bytes: int = 0
    physical_rows: int = 0
    sentinel_rows: int = 0
    kind: DescriptorKind = DescriptorKind.INTERNAL

    def __post_init__(self) -> None:
        _name(self.context)
        _name(self.family)
        if type(self.axes) is not tuple or not self.axes or len(self.axes) > 16:
            _invalid()
        for axis in self.axes:
            _unit(axis)
        for value in (
            self.scalar_fields_per_record,
            self.record_bytes,
            self.framing_bytes,
            self.separator_bytes,
            self.physical_rows,
            self.sentinel_rows,
        ):
            _unit(value)
        if type(self.kind) is not DescriptorKind:
            _invalid()
        if self.kind is not DescriptorKind.INTERNAL and (
            self.physical_rows or self.sentinel_rows or self.scalar_fields_per_record
        ):
            _invalid()


@dataclass(frozen=True, slots=True)
class OutputShape:
    """Cumulative units; physical_rows excludes sentinel_rows.

    logical_records counts named internal family entries, scalar_fields counts
    their operands, encoded_bytes counts their complete transfer encoding.
    public_points/public_bytes count dense output independently. Barriers have
    their own cardinality and contribute framing/payload bytes to public_bytes.
    These separate ceilings must all fit; rows cannot replace logical units.
    """

    logical_records: int = 0
    scalar_fields: int = 0
    physical_rows: int = 0
    sentinel_rows: int = 0
    encoded_bytes: int = 0
    public_points: int = 0
    public_bytes: int = 0
    projection_barriers: int = 0

    def __post_init__(self) -> None:
        for field in fields(self):
            _unit(getattr(self, field.name))


def _sum_shapes(a: OutputShape, b: OutputShape) -> OutputShape:
    return OutputShape(*(_add(getattr(a, f.name), getattr(b, f.name)) for f in fields(a)))


def describe_output_plan(descriptors: tuple[OutputDescriptor, ...]) -> OutputShape:
    """Meter compact recipes BEFORE any flattening or Cartesian allocation.

    Deliberately accepts no generator/callback, query, cells or schedule. Work
    is proportional to supplied descriptors and axes, never their product.
    """
    if type(descriptors) is not tuple:
        _invalid()
    seen: set[tuple[str, str]] = set()
    total = OutputShape()
    for descriptor in descriptors:
        if type(descriptor) is not OutputDescriptor:
            _invalid()
        identity = (descriptor.context, descriptor.family)
        if identity in seen:
            _invalid()
        seen.add(identity)
        count = 1
        for axis in descriptor.axes:
            count = _mul(count, axis)
        size = _add(
            descriptor.framing_bytes,
            _add(
                _mul(count, descriptor.record_bytes),
                _mul(max(0, count - 1), descriptor.separator_bytes),
            ),
        )
        if descriptor.kind is DescriptorKind.INTERNAL:
            shape = OutputShape(
                logical_records=count,
                scalar_fields=_mul(count, descriptor.scalar_fields_per_record),
                physical_rows=descriptor.physical_rows,
                sentinel_rows=descriptor.sentinel_rows,
                encoded_bytes=size,
            )
        elif descriptor.kind is DescriptorKind.PUBLIC:
            shape = OutputShape(public_points=count, public_bytes=size)
        else:
            shape = OutputShape(projection_barriers=count, public_bytes=size)
        total = _sum_shapes(total, shape)
    return total


def json_string_bytes(value: str) -> int:
    """Exact ensure_ascii=False JSON string UTF8 size, including quotes.

    Matches dashboard canonical escaping without constructing JSON/UTF8 buffers.
    Not a generic serializer or a DTO validator; callers supply other framing
    and exact numeric/MetricValue recipes. Lone surrogates cannot encode as UTF8.
    """
    if type(value) is not str:
        _invalid()
    size = 2
    for char in value:
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            _invalid()
        if char in '"\\\b\f\n\r\t':
            width = 2
        elif code < 32:
            width = 6
        else:
            width = 1 if code < 128 else 2 if code < 2048 else 3 if code < 65536 else 4
        size = _add(size, width)
    return size


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    """Caller-supplied positive bounded integers, never inferred approval.

    No default byte budget or frontend/input cap is imported. These are
    operational declarations, not authority tokens or changed serving limits.
    Command ceilings may only tighten B003: body<=192, direct<=240,
    cleanup<=48, provider<=16, all commands including provider tails<=256.
    Ordinary body includes setup/diagnostics; direct also includes cleanup.
    Provider tails consume their independent reserve and the total.
    """

    logical_records: int
    scalar_fields: int
    physical_rows: int
    sentinel_rows: int
    encoded_bytes: int
    public_points: int
    public_bytes: int
    projection_barriers: int
    body_commands: int
    direct_commands: int
    cleanup_commands: int
    provider_commands: int
    total_commands: int

    def __post_init__(self) -> None:
        for field in fields(self):
            _unit(getattr(self, field.name), positive=True)
        if (
            self.body_commands > 192
            or self.direct_commands > 240
            or self.cleanup_commands > 48
            or self.provider_commands > 16
            or self.total_commands > 256
        ):
            _invalid()


@dataclass(frozen=True, slots=True)
class CommandCounts:
    body: int = 0
    setup: int = 0
    diagnostics: int = 0
    cleanup: int = 0
    provider: int = 0

    def __post_init__(self) -> None:
        for field in fields(self):
            _unit(getattr(self, field.name))


@dataclass(frozen=True, slots=True)
class Fits:
    """Declared arithmetic fits only; no completeness or authority assertion."""


@dataclass(frozen=True, slots=True)
class PlanNotAdmissible:
    """Internal unwired planning result; never translate to a public refusal."""

    exceeded: tuple[str, ...]


def check_plan_budget(
    shape: OutputShape,
    limits: BudgetLimits,
    commands: CommandCounts = CommandCounts(),
) -> Fits | PlanNotAdmissible:
    if type(shape) is not OutputShape or type(limits) is not BudgetLimits:
        _invalid()
    if type(commands) is not CommandCounts:
        _invalid()
    body = _add(_add(commands.body, commands.setup), commands.diagnostics)
    direct = _add(body, commands.cleanup)
    total = _add(direct, commands.provider)
    exceeded = tuple(
        f.name for f in fields(shape) if getattr(shape, f.name) > getattr(limits, f.name)
    )
    for name, amount in (
        ("body_commands", body),
        ("direct_commands", direct),
        ("cleanup_commands", commands.cleanup),
        ("provider_commands", commands.provider),
        ("total_commands", total),
    ):
        if amount > getattr(limits, name):
            exceeded += (name,)
    return PlanNotAdmissible(exceeded) if exceeded else Fits()


@dataclass(frozen=True, slots=True)
class Reservation:
    """Local ledger handle only, not trusted provenance or an authority token."""

    ordinal: int
    command_kind: str
    shape: OutputShape


class BudgetLedger:
    """Reserve before opening/allocating results; reconcile exact staged totals.

    Rejections do not mutate the ledger. Reservations accumulate even after
    observation, so commands/families cannot recycle request-wide capacity.
    Observe compares all units including sentinel rows and bytes, and requires
    the identical issued handle; copied/foreign/replayed handles are invalid.
    The caller must count real stream rows/operands/bytes; supplied observation
    equality itself proves no SQL completeness, EOF, authority or scan bound.
    """

    def __init__(self, limits: BudgetLimits) -> None:
        if type(limits) is not BudgetLimits:
            _invalid()
        self._limits = limits
        self._shape = OutputShape()
        self._commands = CommandCounts()
        self._pending: dict[int, Reservation] = {}
        self._next = 0

    def reserve(self, command_kind: str, shape: OutputShape) -> Reservation | PlanNotAdmissible:
        if (
            type(command_kind) is not str
            or command_kind
            not in {
                "body",
                "setup",
                "diagnostics",
                "cleanup",
                "provider",
            }
            or type(shape) is not OutputShape
        ):
            _invalid()
        candidate = _sum_shapes(self._shape, shape)
        counts = CommandCounts(
            **{
                f.name: _add(getattr(self._commands, f.name), int(f.name == command_kind))
                for f in fields(self._commands)
            }
        )
        result = check_plan_budget(candidate, self._limits, counts)
        if isinstance(result, PlanNotAdmissible):
            return result
        reservation = Reservation(self._next, command_kind, shape)
        self._pending[self._next] = reservation
        self._next += 1
        self._shape, self._commands = candidate, counts
        return reservation

    def observe(self, reservation: Reservation, actual_shape: OutputShape) -> None:
        if type(reservation) is not Reservation or type(actual_shape) is not OutputShape:
            _invalid()
        if self._pending.get(reservation.ordinal) is not reservation:
            _invalid()
        if actual_shape != reservation.shape:
            _invalid()
        del self._pending[reservation.ordinal]

    def finish(self) -> OutputShape:
        if self._pending:
            _invalid()
        return self._shape
