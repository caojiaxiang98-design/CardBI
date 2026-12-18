"""Nonformal serving resource ceilings, not dataset-v1/business validity limits.

No canonical bytes, metrics or source policy depend on this module. Oversized
historical datasets remain stored; this serving implementation refuses them.
"""

from collections.abc import Mapping

from cardbi.contracts.report_input import ReportInputManifest, SafeCode, _reject
from cardbi.contracts.report_metrics import BucketDefinition
from .dataset_contracts import DashboardDataset
from .publication_contracts import DatasetHeader

MEMBERS = 2_000_000
CELLS = 100_000
INPUTS = 62
DEPENDENCIES = 32
BUCKET_EDGES = 8192


def capacity(relation: str) -> int:
    return {
        "dataset": 1,
        "publication": 1,
        "input": INPUTS,
        "member": MEMBERS,
        "cell": CELLS,
        "dependency": DEPENDENCIES,
        "bucket": BUCKET_EDGES,
    }[relation]


def check_count(relation: str, count: int, *, expected: int | None = None) -> None:
    if type(count) is not int or count < 0:
        _reject(SafeCode.INPUT_MISMATCH)
    if count > capacity(relation):
        _reject(SafeCode.LIMIT_EXCEEDED)
    if expected is not None:
        if type(expected) is not int or expected < 0:
            _reject(SafeCode.INPUT_MISMATCH)
        if expected > capacity(relation):
            _reject(SafeCode.LIMIT_EXCEEDED)
        if count != expected:
            _reject(SafeCode.INPUT_MISMATCH)


def row_limit(relation: str, expected: int | None = None) -> int:
    if expected is None:
        return capacity(relation) + 1
    check_count(relation, expected)
    return expected + 1


def _tuple_count(value: object, relation: str) -> int:
    # A tuple subclass may override __len__; only builtin tuples are admissible.
    if type(value) is not tuple:
        _reject(SafeCode.INVALID_CONTRACT)
    size = len(value)
    check_count(relation, size)
    return size


def check_header(header: DatasetHeader) -> None:
    for relation, count in (
        ("input", header.input_count),
        ("member", header.member_count),
        ("cell", header.cell_count),
    ):
        check_count(relation, count)


def check_dataset(dataset: DashboardDataset) -> None:
    """Resource veto only; full trusted authentication/revalidation is still required."""
    if not isinstance(dataset, DashboardDataset) or not isinstance(
        dataset.manifest, ReportInputManifest
    ):
        _reject(SafeCode.INVALID_CONTRACT)
    for relation, value in (
        ("input", dataset.evidence),
        ("input", dataset.manifest.inputs),
        ("member", dataset.members),
        ("cell", dataset.cells),
        ("dependency", dataset.manifest.dependencies),
    ):
        _tuple_count(value, relation)
    _tuple_count(dataset.bucket_definitions, "bucket")
    edges = 0
    for definition in dataset.bucket_definitions:
        if not isinstance(definition, BucketDefinition):
            _reject(SafeCode.INVALID_CONTRACT)
        edges += _tuple_count(definition.edges, "bucket")
        check_count("bucket", edges)


def check_encoded(encoded: Mapping[str, tuple[dict[str, object], ...]]) -> None:
    for relation in ("dataset", "input", "member", "cell", "dependency", "bucket"):
        _tuple_count(encoded[relation], relation)
