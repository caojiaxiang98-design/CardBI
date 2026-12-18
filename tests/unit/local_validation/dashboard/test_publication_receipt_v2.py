"""Inactive B002 data contract: independent scalar fingerprints, no SQL/state auth."""

from dataclasses import fields
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
import importlib
import inspect
import json

import pytest

from cardbi.contracts.report_input import SnapshotContractError, _canonical, _wire
from cardbi.local_validation.dashboard.publication_contracts import (
    DashboardDatasetReceipt,
    receipt_digest,
)

V1 = (
    "snapshot_id",
    "build_id",
    "actor_ref",
    "scope_sha256",
    "expected_generation",
    "generation",
    "lease_generation",
    "owner_sha256",
    "receipt_id",
    "receipt_sha256",
    "dataset_sha256",
    "manifest_sha256",
    "member_sha256",
    "dependency_sha256",
    "input_count",
    "member_count",
    "cell_count",
    "dependency_count",
    "published_at_utc",
)
EXTRA = ("receipt_version", "cell_root_sha256", "member_root_sha256", "read_metadata_sha256")
NOW = datetime(2026, 10, 27, 1, 2, 3, 123456, UTC)


def module():
    return importlib.import_module("cardbi.local_validation.dashboard.publication_receipt_v2")


def independent_digest(domain, pairs):
    return sha256(
        json.dumps(
            {"domain": domain, "value": pairs},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def values(version=2):
    row = dict(
        snapshot_id="a" * 64,
        build_id="synthetic-build",
        actor_ref="synthetic-actor",
        scope_sha256="b" * 64,
        expected_generation=7,
        generation=8,
        lease_generation=3,
        owner_sha256="c" * 64,
        dataset_sha256="d" * 64,
        manifest_sha256="e" * 64,
        member_sha256="f" * 64,
        dependency_sha256="0" * 64,
        input_count=2,
        member_count=9,
        cell_count=3,
        dependency_count=4,
        published_at_utc=NOW,
    )
    row["receipt_id"] = (
        "a560adfc01af621e11ab780cfd4fcacebf93466c1892d6ca963f8fc42fc4956d"
        if version == 1
        else "81e1aafa8994a3e1806949b6b2f881959c0757965d67cec82cebb68e1ff162d5"
    )
    row["receipt_sha256"] = (
        "6a492028f47edb2b4fba1d59f36c4ff90fa4167b0f03f812660b18046e1bd1fe"
        if version == 1
        else "5fd525685afd6cb7a4b7ba8b038dead48c82d24b819ea0da9e35f54188b5a88c"
    )
    if version == 2:
        row.update(
            receipt_version=2,
            cell_root_sha256="1" * 64,
            member_root_sha256="2" * 64,
            read_metadata_sha256="3" * 64,
        )
    return row


def test_actual_original_v1_constructor_digest_wire_and_at_time_are_pinned():
    assert tuple(f.name for f in fields(DashboardDatasetReceipt)) == V1
    assert tuple(inspect.signature(DashboardDatasetReceipt).parameters) == V1
    assert all(
        p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        for p in inspect.signature(DashboardDatasetReceipt).parameters.values()
    )
    row = values(1)
    receipt = DashboardDatasetReceipt(*(row[n] for n in V1))
    assert receipt_digest(receipt) == row["receipt_sha256"]
    assert set(_wire(receipt)) == set(V1)
    assert (
        sha256(_canonical(_wire(receipt))).hexdigest()
        == "bb64fc8aa625d69c1848846e41322057b12f8644cc860896895e54351370809a"
    )
    assert (
        receipt.at_time(NOW + timedelta(seconds=1)).receipt_sha256
        == "556d77ae52df172bafaa4d4d56c0d59bf28c9b46eab86527972a08c56d6c2644"
    )


def test_v2_sibling_keyword_only_exact_fields_and_known_answers():
    m = module()
    kind = m.DashboardDatasetReceiptV2
    assert not issubclass(kind, DashboardDatasetReceipt)
    assert tuple(f.name for f in fields(kind)) == V1 + EXTRA
    assert all(
        p.kind is inspect.Parameter.KEYWORD_ONLY
        for p in inspect.signature(kind).parameters.values()
    )
    receipt = kind(**values())
    assert (
        m.receipt_digest_v2(receipt)
        == "5fd525685afd6cb7a4b7ba8b038dead48c82d24b819ea0da9e35f54188b5a88c"
    )
    assert m.publication_id_v2(receipt.build_id, receipt.snapshot_id) == receipt.receipt_id
    assert (
        sha256(_canonical(_wire(receipt))).hexdigest()
        == "33c7284ee1263cabd8ca1f27323ee38223cb3d8a9ac17d5f86d6581ff6a2b6fe"
    )
    assert set(_wire(receipt)) == set(V1 + EXTRA)
    assert not hasattr(receipt, "check") and not hasattr(receipt, "validated")
    with pytest.raises(TypeError):
        kind(*(values()[n] for n in V1 + EXTRA))


def test_at_time_changes_only_time_hash_and_keeps_original_roots_id():
    receipt = module().DashboardDatasetReceiptV2(**values())
    later = receipt.at_time(NOW + timedelta(seconds=1))
    assert (
        later.receipt_sha256 == "63ea324171ddb3ba24780ece296a6d4ed3d7a764865e280ac62ab8f29d23a969"
    )
    assert {
        f.name for f in fields(receipt) if getattr(receipt, f.name) != getattr(later, f.name)
    } == {"published_at_utc", "receipt_sha256"}
    with pytest.raises(SnapshotContractError):
        receipt.at_time(NOW.replace(tzinfo=None))
    object.__setattr__(receipt, "cell_root_sha256", "9" * 64)
    with pytest.raises(SnapshotContractError):
        receipt.at_time(NOW + timedelta(seconds=1))


@pytest.mark.parametrize("name", V1 + EXTRA)
def test_each_field_mutation_rejects_without_resealing(name):
    row = values()
    original = row[name]
    if type(original) is int:
        replacement = original + 1
    elif isinstance(original, datetime):
        replacement = original + timedelta(microseconds=1)
    elif name.endswith("sha256") or name == "snapshot_id":
        replacement = "8" * 64
    else:
        replacement = original + "x"
    row[name] = replacement
    with pytest.raises(SnapshotContractError):
        module().DashboardDatasetReceiptV2(**row)


@pytest.mark.parametrize(
    "name",
    (
        "expected_generation",
        "generation",
        "lease_generation",
        "input_count",
        "member_count",
        "cell_count",
        "dependency_count",
        "receipt_version",
    ),
)
@pytest.mark.parametrize("bad", [True, -1, 2**64, "2", 2.0, None])
def test_strict_integer_types_no_bool_coercion_or_null(name, bad):
    row = values()
    row[name] = bad
    with pytest.raises(SnapshotContractError):
        module().DashboardDatasetReceiptV2(**row)


@pytest.mark.parametrize("name", EXTRA[1:])
@pytest.mark.parametrize("bad", [None, True, "", "A" * 64, "1" * 63, "1" * 65, "g" * 64])
def test_all_three_roots_are_mandatory_canonical_digest_strings(name, bad):
    row = values()
    row[name] = bad
    with pytest.raises(SnapshotContractError):
        module().DashboardDatasetReceiptV2(**row)


def test_fingerprint_order_and_new_id_are_explicit_and_domain_separated():
    m = module()
    row = values()
    pairs = [
        [
            n,
            NOW.isoformat(timespec="microseconds").replace("+00:00", "Z")
            if n == "published_at_utc"
            else row[n],
        ]
        for n in V1 + EXTRA
        if n != "receipt_sha256"
    ]
    assert independent_digest("cardbi.dashboard-publication.v2", pairs) == row["receipt_sha256"]
    assert independent_digest("cardbi.dashboard-publication.v1", pairs) != row["receipt_sha256"]
    row["receipt_id"] = values(1)["receipt_id"]
    pairs = [
        [
            n,
            row[n].isoformat(timespec="microseconds").replace("+00:00", "Z")
            if n == "published_at_utc"
            else row[n],
        ]
        for n in V1 + EXTRA
        if n != "receipt_sha256"
    ]
    row["receipt_sha256"] = independent_digest("cardbi.dashboard-publication.v2", pairs)
    with pytest.raises(SnapshotContractError):
        m.DashboardDatasetReceiptV2(**row)


def test_schema_mode_is_required_exact_legacy_vs_expanded_and_never_inferred():
    m = module()
    old = values(1)
    assert type(m.decode_publication_row(old, schema="legacy19")) is DashboardDatasetReceipt
    expanded = dict(old, **{n: None for n in EXTRA})
    decoded = m.decode_publication_row(expanded, schema="expanded23")
    assert type(decoded) is DashboardDatasetReceipt and set(_wire(decoded)) == set(V1)
    assert _wire(decoded) == _wire(DashboardDatasetReceipt(**old))
    new = m.decode_publication_row(values(), schema="expanded23")
    assert type(new) is m.DashboardDatasetReceiptV2
    for row, mode in (
        (old, "expanded23"),
        (expanded, "legacy19"),
        (values(), "legacy19"),
        (old, "auto"),
        (old, None),
        (dict(expanded, unexpected=None), "expanded23"),
    ):
        with pytest.raises(SnapshotContractError):
            m.decode_publication_row(row, schema=mode)
    with pytest.raises(TypeError):
        m.decode_publication_row(old)


@pytest.mark.parametrize("mask", range(1, 15))
def test_all_partial_null_patterns_reject_without_fallback(mask):
    row = values()
    for index, name in enumerate(EXTRA):
        if mask & (1 << index):
            row[name] = None
    with pytest.raises(SnapshotContractError):
        module().decode_publication_row(row, schema="expanded23")


def test_dispatch_v2_does_not_construct_v1_to_authenticate(monkeypatch):
    m = module()
    monkeypatch.setattr(
        m, "DashboardDatasetReceipt", lambda **_: pytest.fail("fake v1 authentication")
    )
    assert (
        type(m.decode_publication_row(values(), schema="expanded23")) is m.DashboardDatasetReceiptV2
    )


@pytest.mark.parametrize("bad", [0, 1, 3, True, "2"])
def test_unknown_or_coerced_version_never_falls_back(bad):
    row = values()
    row["receipt_version"] = bad
    with pytest.raises(SnapshotContractError):
        module().decode_publication_row(row, schema="expanded23")


def test_strings_time_and_generation_relation_stay_strict():
    m = module()
    for name, bad in (
        ("build_id", "x" * 65),
        ("actor_ref", "x" * 129),
        ("receipt_id", "x" * 129),
        ("actor_ref", None),
        ("scope_sha256", "A" * 64),
        ("generation", 7),
        ("published_at_utc", NOW.replace(tzinfo=None)),
        ("published_at_utc", NOW.replace(tzinfo=timezone(timedelta(hours=1)))),
    ):
        row = values()
        row[name] = bad
        with pytest.raises(SnapshotContractError):
            m.DashboardDatasetReceiptV2(**row)


def test_import_and_v2_wire_do_not_change_actual_v1_contract():
    module().DashboardDatasetReceiptV2(**values())
    test_actual_original_v1_constructor_digest_wire_and_at_time_are_pinned()


@pytest.mark.parametrize("name", V1 + EXTRA)
def test_expanded_missing_any_field_rejects_without_schema_guess(name):
    row = values()
    del row[name]
    with pytest.raises(SnapshotContractError):
        module().decode_publication_row(row, schema="expanded23")


def test_sql_row_dispatch_is_not_a_wire_parser_or_null_version_downgrade():
    m = module()
    receipt = m.DashboardDatasetReceiptV2(**values())
    with pytest.raises(SnapshotContractError):
        m.decode_publication_row(_wire(receipt), schema="expanded23")  # time is a wire string
    row = dict(values(), **{name: None for name in EXTRA})
    with pytest.raises(SnapshotContractError):
        m.decode_publication_row(row, schema="expanded23")  # V2 fingerprint cannot be V1.


def test_non_schema_containers_and_unicode_bad_scalar_are_typed_failures():
    from types import MappingProxyType

    m = module()
    for bad in (None, MappingProxyType(values()), list(values().items())):
        with pytest.raises(SnapshotContractError):
            m.decode_publication_row(bad, schema="expanded23")
    for version, mode in ((1, "legacy19"), (2, "expanded23")):
        row = values(version)
        row["actor_ref"] = "\ud800"
        with pytest.raises(SnapshotContractError):
            m.decode_publication_row(row, schema=mode)
