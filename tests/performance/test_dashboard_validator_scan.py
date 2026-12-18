"""Validator scan bound without replacing tuples, hashes, or member validation."""

from collections import Counter
from copy import deepcopy

import pytest

from cardbi.contracts.report_input import SnapshotContractError, canonical_manifest
from cardbi.local_validation.dashboard import dataset_contracts as contracts
from tests.performance.test_dashboard_baseline import make_baseline_fixture
from tests.unit.local_validation.dashboard.test_dataset import build
from tests.unit.local_validation.test_report_builder import fixture


@pytest.fixture(scope="module")
def representative():
    return make_baseline_fixture(transaction_count=8000, merchant_count=1000).dataset


def test_member_index_walk_is_linear_not_one_full_scan_per_receipt(representative, monkeypatch):
    reads = Counter()
    original_get = contracts.DatasetMember.__getattribute__
    original_validate = contracts.DatasetMember.__post_init__
    original_digest = contracts.dataset_digest

    def observed_get(member, name):
        if name == "input_version_id":
            reads["input_ids"] += 1
        return original_get(member, name)

    def observed_validate(member):
        reads["validated_members"] += 1
        return original_validate(member)

    def observed_digest(dataset):
        reads["full_digests"] += 1
        return original_digest(dataset)

    with monkeypatch.context() as patch:
        patch.setattr(contracts.DatasetMember, "__getattribute__", observed_get)
        patch.setattr(contracts.DatasetMember, "__post_init__", observed_validate)
        patch.setattr(contracts, "dataset_digest", observed_digest)
        representative.revalidate()
    assert reads["full_digests"] == 2
    assert reads["validated_members"] == 8000
    assert reads["input_ids"] <= 12 * 8000, reads
    assert representative.dataset_sha256 == (
        "6076f5a419b8c24f12d11ef0cd90d36592604d82dce6e4347cbf83b70cd22296"
    )
    assert contracts.dataset_digest(representative) == representative.dataset_sha256


def _reseal(dataset):
    object.__setattr__(dataset, "dataset_sha256", contracts.dataset_digest(dataset))


@pytest.mark.parametrize("mutation", ["nested", "order", "count", "member_hash", "accepted_hash"])
def test_resealed_corruption_is_still_rejected_by_index_validation(mutation):
    from hashlib import sha256

    dataset = deepcopy(build())
    if mutation == "nested":
        object.__setattr__(dataset.members[0], "canonical_digest", "not-a-digest")
    elif mutation == "order":
        object.__setattr__(dataset, "members", tuple(reversed(dataset.members)))
    elif mutation == "count":
        evidence = dataset.evidence[0]
        for name in ("accepted_count", "parsed_count", "raw_count"):
            object.__setattr__(evidence, name, getattr(evidence, name) + 1)
    elif mutation == "member_hash":
        object.__setattr__(dataset.evidence[0], "member_sha256", "f" * 64)
    else:
        chosen = dataset.evidence[0].selection
        object.__setattr__(chosen, "accepted_content_sha256", "f" * 64)
        object.__setattr__(
            dataset.manifest,
            "manifest_sha256",
            sha256(canonical_manifest(dataset.manifest)).hexdigest(),
        )
    _reseal(dataset)  # an outer matching checksum must not hide structural corruption
    original_order = dataset.members
    with pytest.raises(SnapshotContractError):
        dataset.revalidate()
    assert dataset.members is original_order


def test_empty_62_receipt_index_retains_zero_member_hashes():
    from datetime import date
    from cardbi.contracts.report_input import DateWindow
    from cardbi.local_validation.dashboard.contracts import DashboardScope
    from tests.helpers.local_validation import AUB, SWIFTPASS

    scope = DashboardScope(
        DateWindow(date(2026, 10, 1), date(2026, 10, 31)), None, (AUB, SWIFTPASS)
    )
    dataset = build(fixture(days=tuple(range(1, 32)), empty=True)[0], scope)
    dataset.revalidate()
    assert len(dataset.evidence) == 62 and dataset.members == () and dataset.cells == ()
    assert all(e.accepted_count == 0 for e in dataset.evidence)
    assert contracts.dataset_digest(dataset) == dataset.dataset_sha256


def test_second_full_digest_still_catches_mid_validation_mutation(monkeypatch):
    dataset = build()
    original = contracts.DatasetMember.__post_init__
    original_digest = contracts.dataset_digest
    seen = []

    def member_validate(member):
        original(member)
        object.__setattr__(dataset, "snapshot_id", "f" * 64)

    def digest(value):
        seen.append(value.snapshot_id)
        return original_digest(value)

    monkeypatch.setattr(contracts.DatasetMember, "__post_init__", member_validate)
    monkeypatch.setattr(contracts, "dataset_digest", digest)
    with pytest.raises(SnapshotContractError, match="DIGEST_MISMATCH"):
        dataset.revalidate()
    assert seen == ["a" * 64, "f" * 64]
