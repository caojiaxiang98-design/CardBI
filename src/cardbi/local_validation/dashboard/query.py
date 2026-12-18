"""Authorized held reads; this service has no source or SQL capability."""

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Protocol

from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SafeCode, _reject, _digest, _text
from .contracts import DashboardQuery, DashboardView, query_sha256
from .dataset_contracts import DashboardDataset
from .presentation import project_dashboard
from . import query_core
from .query_core import query_options
from .query_contracts import DashboardOption, DIMENSIONS
from .query_cursor import MAX_CURSOR_CHARS, OptionCursor


class DatasetReads(Protocol):
    def hold(
        self, snapshot_id: str, actor: Principal
    ) -> AbstractContextManager[DashboardDataset]: ...


@dataclass(frozen=True, slots=True, repr=False)
class DashboardOptions:
    snapshot_id: str
    dataset_sha256: str
    query_sha256: str
    dimension: str
    options: tuple[DashboardOption, ...]
    selected: tuple[DashboardOption, ...]
    next_cursor: str | None
    version: str = field(default="cardbi.dashboard-options.v1", init=False)

    def __post_init__(self) -> None:
        for value in (self.snapshot_id, self.dataset_sha256, self.query_sha256):
            _digest(value)
        if self.dimension not in DIMENSIONS or self.version != "cardbi.dashboard-options.v1":
            _reject()
        for values in (self.options, self.selected):
            if type(values) is not tuple or len(values) > 100:
                _reject(SafeCode.LIMIT_EXCEEDED)
            for option in values:
                if type(option) is not DashboardOption:
                    _reject()
                option.__post_init__()
        if self.next_cursor is not None:
            _text(self.next_cursor, MAX_CURSOR_CHARS)


@dataclass(frozen=True, slots=True, repr=False)
class DashboardOptionsBatch:
    snapshot_id: str
    dataset_sha256: str
    query_sha256: str
    pages: tuple[DashboardOptions, ...]
    version: str = field(default="cardbi.dashboard-options-batch.v1", init=False)

    def __post_init__(self) -> None:
        for value in (self.snapshot_id, self.dataset_sha256, self.query_sha256):
            _digest(value)
        if self.version != "cardbi.dashboard-options-batch.v1":
            _reject()
        if type(self.pages) is not tuple or len(self.pages) != len(DIMENSIONS):
            _reject()
        for dimension, page in zip(DIMENSIONS, self.pages, strict=True):
            if type(page) is not DashboardOptions:
                _reject()
            page.__post_init__()
            if page.dimension != dimension or (
                page.snapshot_id,
                page.dataset_sha256,
                page.query_sha256,
            ) != (self.snapshot_id, self.dataset_sha256, self.query_sha256):
                _reject(SafeCode.INPUT_MISMATCH)


def _authorize(query: DashboardQuery, actor: Principal) -> None:
    actor.__post_init__()
    query_sha256(query)
    if not set(query.selection.scope.institution_ids) <= set(actor.institution_ids):
        _reject(SafeCode.UNAUTHORIZED)


def _context(
    query: DashboardQuery, dimension: str, actor: Principal, limit: int
) -> tuple[str, ...]:
    return (actor.actor_ref, query.snapshot_id, query_sha256(query), dimension, str(limit))


class DashboardQueryService:
    def __init__(self, reader: DatasetReads, *, cursor_key: bytes) -> None:
        self._reader = reader
        self._cursor = OptionCursor(cursor_key)

    def query(self, query: DashboardQuery, actor: Principal) -> DashboardView:
        _authorize(query, actor)
        with self._reader.hold(query.snapshot_id, actor) as dataset:
            return project_dashboard(dataset, query)

    def options(
        self,
        query: DashboardQuery,
        dimension: str,
        after: str | None,
        actor: Principal,
        *,
        limit: int = 50,
    ) -> DashboardOptions:
        _authorize(query, actor)
        if type(dimension) is not str or dimension not in DIMENSIONS:
            _reject(SafeCode.UNKNOWN_DIMENSION)
        if type(limit) is not int or not 1 <= limit <= 100:
            _reject(SafeCode.LIMIT_EXCEEDED)
        context = _context(query, dimension, actor, limit)
        # A cursor authenticates request context before repository work. Its
        # dataset hash is checked again after the trusted hold is acquired.
        position = None
        cursor_dataset = None
        if after is not None:
            if type(after) is not str or len(after) > MAX_CURSOR_CHARS:
                _reject(SafeCode.INVALID_ID)
            # Dataset digest is carried separately in the signed outer position.
            digest_token, separator, inner = after.partition("~")
            if not separator or len(digest_token) != 64:
                _reject(SafeCode.INVALID_ID)
            cursor_dataset = digest_token
            position = self._cursor.open(
                inner, (*context, digest_token), merchant=dimension == "merchant_keys"
            )
        with self._reader.hold(query.snapshot_id, actor) as dataset:
            if cursor_dataset is not None and cursor_dataset != dataset.dataset_sha256:
                _reject(SafeCode.INPUT_MISMATCH)
            page = query_options(dataset, query, dimension, position, limit)
            token = (
                None
                if page.next_after is None
                else dataset.dataset_sha256
                + "~"
                + self._cursor.seal((*context, dataset.dataset_sha256), page.next_after)
            )
            return DashboardOptions(
                page.snapshot_id,
                page.dataset_sha256,
                page.query_sha256,
                page.dimension,
                page.options,
                page.selected,
                token,
            )

    def options_batch(
        self, query: DashboardQuery, actor: Principal, *, limit: int = 50
    ) -> DashboardOptionsBatch:
        _authorize(query, actor)
        if type(limit) is not int or not 1 <= limit <= 100:
            _reject(SafeCode.LIMIT_EXCEEDED)
        digest = query_sha256(query)
        with self._reader.hold(query.snapshot_id, actor) as dataset:
            prepared = query_core.prepare_query(dataset, query)
            pages = []
            for dimension in DIMENSIONS:
                page = query_core._prepared_options(prepared, dimension, None, limit, digest)
                context = (
                    actor.actor_ref,
                    query.snapshot_id,
                    digest,
                    dimension,
                    str(limit),
                    dataset.dataset_sha256,
                )
                token = (
                    None
                    if page.next_after is None
                    else dataset.dataset_sha256 + "~" + self._cursor.seal(context, page.next_after)
                )
                pages.append(
                    DashboardOptions(
                        page.snapshot_id,
                        page.dataset_sha256,
                        digest,
                        dimension,
                        page.options,
                        page.selected,
                        token,
                    )
                )
            result = DashboardOptionsBatch(
                dataset.snapshot_id, dataset.dataset_sha256, digest, tuple(pages)
            )
        return result
