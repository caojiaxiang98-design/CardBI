from dataclasses import FrozenInstanceError
from datetime import date
from types import SimpleNamespace
from typing import Any, cast

import pytest

from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.deduplication import ClassificationResult
from cardbi.ingestion.card_order2.input_version import (
    InputVersionUnavailable,
    build_input_version_candidate,
)
from cardbi.ingestion.card_order2.schema import CARD_ORDER2_PARSER_VERSION
from cardbi.ingestion.raw_verifier import VerifiedRawPackage


def package(rows: int = 0) -> VerifiedRawPackage:
    manifest = SimpleNamespace(
        batch_identity=BatchIdentity("source", "inst", date(2026, 8, 1)),
        run_id="01K5N7PYN6H0W7M4G3N9C3D2AA",
        raw_row_count=rows,
    )
    value = SimpleNamespace(manifest=manifest, actual_sha256="a" * 64, parsed_row_count=rows)
    return cast(VerifiedRawPackage, cast(Any, value))


def classification(*, conflict: int = 0, quarantine: int = 0) -> ClassificationResult:
    return ClassificationResult((), (), (), 0, 0, conflict, quarantine)


def test_input_candidate_binds_incremented_parser_version() -> None:
    candidate = build_input_version_candidate(package(), classification())
    assert candidate.parser_version == CARD_ORDER2_PARSER_VERSION == "card_order2.parser.v2"


def test_zero_row_candidate_is_stable_and_deterministic() -> None:
    first = build_input_version_candidate(package(), classification())
    second = build_input_version_candidate(package(), classification())
    assert first == second
    assert len(first.input_version_id) == 64
    assert first.raw_count == first.parsed_count == first.accepted_count == 0


@pytest.mark.parametrize(("conflict", "quarantine"), [(1, 0), (0, 1)])
def test_noncommittable_classification_has_safe_failure(conflict: int, quarantine: int) -> None:
    with pytest.raises(InputVersionUnavailable) as exc:
        build_input_version_candidate(
            package(1), classification(conflict=conflict, quarantine=quarantine)
        )
    assert str(exc.value) == "classification is not committable"


def test_raw_hash_changes_candidate_identity() -> None:
    first = package()
    second = cast(
        VerifiedRawPackage,
        cast(
            Any,
            SimpleNamespace(manifest=first.manifest, actual_sha256="b" * 64, parsed_row_count=0),
        ),
    )
    assert (
        build_input_version_candidate(first, classification()).input_version_id
        != build_input_version_candidate(second, classification()).input_version_id
    )


def test_candidate_is_immutable_and_has_safe_repr() -> None:
    candidate = build_input_version_candidate(package(), classification())
    with pytest.raises(FrozenInstanceError):
        candidate.run_id = "secret"  # type: ignore[misc]
    assert candidate.run_id not in repr(candidate)
    assert candidate.batch_identity.institution_id not in repr(candidate)


@pytest.mark.parametrize(
    ("field", "value"),
    [("actual_sha256", "b" * 64), ("parsed_row_count", 1)],
)
def test_each_package_bound_field_changes_candidate_identity(field: str, value: object) -> None:
    first = package()
    changed = SimpleNamespace(
        manifest=first.manifest,
        actual_sha256=first.actual_sha256,
        parsed_row_count=first.parsed_row_count,
    )
    setattr(changed, field, value)
    assert build_input_version_candidate(first, classification()).input_version_id != (
        build_input_version_candidate(
            cast(VerifiedRawPackage, cast(Any, changed)), classification()
        ).input_version_id
    )
