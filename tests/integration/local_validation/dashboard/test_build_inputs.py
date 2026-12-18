"""Controller-only native adapter cases; collect-only until explicit capability.

No source startup, environment, engines, DDL, accounts, grants or cleanup here.
Controller prepares genuine retained synthetic native proofs and a live claimed
build; the runtime factory remains a separate parent-owned integration gate.
"""

from dataclasses import dataclass
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime

import pytest
from sqlalchemy import select, text

from cardbi.contracts.access import Principal
from cardbi.local_validation.contracts import LocalInputReceipt
from cardbi.local_validation.dashboard.build_contracts import (
    BuildStore,
    BuildLeaseScopes,
    Identity,
    WriterFactory,
)
from cardbi.local_validation.dashboard.build_inputs import (
    DashboardFixedInputAuthority,
    MySqlDashboardInitialSelection,
)
from cardbi.local_validation.dashboard.contracts import DashboardScope
from cardbi.local_validation.dashboard.dataset import build_dataset
from cardbi.local_validation.dashboard.publication_contracts import BuildRecord
from cardbi.local_validation.dashboard.schema import local_dashboard_input
from cardbi.local_validation.input_repository import MySqlLocalInputRepository


@dataclass(frozen=True)
class NativeBuildInputs:
    repository: MySqlLocalInputRepository
    actor: Principal
    scope: DashboardScope
    receipts: tuple[LocalInputReceipt, ...]
    identity: Identity
    builds: BuildStore
    record: BuildRecord
    writers: WriterFactory
    clock: Callable[[], datetime]
    leases: BuildLeaseScopes


BUILD_INPUT_CASE: pytest.StashKey[NativeBuildInputs] = pytest.StashKey()


@pytest.fixture
def adapter_case(request):
    case = request.config.stash.get(BUILD_INPUT_CASE, None)
    if type(case) is not NativeBuildInputs:
        pytest.skip("UNRUN: controller must inject isolated native build-input capability")
    engine = case.repository._engine
    if (engine.url.host, engine.url.port, engine.url.database, engine.url.username) != (
        "127.0.0.1",
        3307,
        "cardbi_test",
        "cardbi_dashboard_worker_test",
    ):
        raise RuntimeError("Only the approved new worker identity may read native input facts")
    with engine.connect() as connection:
        current, database, version = connection.execute(
            text("SELECT CURRENT_USER(), DATABASE(), VERSION()")
        ).one()
        if (
            current.partition("@")[0] != engine.url.username
            or database != "cardbi_test"
            or not version.startswith("8.4.")
            or connection.get_isolation_level() != "READ COMMITTED"
        ):
            raise RuntimeError("Native adapter identity/isolation refused")
    return case


@contextmanager
def pinned_case(case, *, record=None, receipts=None, dependencies=None):
    authority = DashboardFixedInputAuthority(
        case.repository, reauthorize=case.identity, clock=case.clock
    )
    with case.leases.hold(case.record if record is None else record) as lease:
        with authority.hold_exact(
            case.scope,
            case.receipts if receipts is None else receipts,
            case.actor,
            dependencies,
            lease=lease,
        ) as held:
            yield lease, held


def test_native_exact_hold_through_freeze_and_real_publication(adapter_case):
    case = adapter_case
    with pinned_case(case) as (lease, held):
        with lease.gate():
            frozen = case.builds.freeze(lease.record, case.actor, held)
        assert frozen.receipts == held.receipts
        assert frozen.dependencies == held.bundle.manifest.dependencies
        record = lease.checkpoint()
        dataset = build_dataset(held.bundle, case.scope, frozen.snapshot_id)
        record = lease.checkpoint()
        receipt = case.writers(
            frozen.context(record, case.actor), held.publication_inputs, lease=lease
        ).publish(dataset, frozen.expected_generation)
        assert case.builds.publication(record.build_id, case.actor) == receipt
        held.before_commit()


def test_native_freeze_protects_input_raw_before_candidate_exists(adapter_case):
    case = adapter_case
    with pinned_case(case) as (lease, held):
        with lease.gate():
            frozen = case.builds.freeze(lease.record, case.actor, held)
        with case.repository._engine.connect() as connection:
            assert (
                connection.execute(
                    select(local_dashboard_input).where(
                        local_dashboard_input.c.snapshot_id == frozen.snapshot_id
                    )
                ).first()
                is None
            )
        decisions = {row.input_version_id: row for row in case.repository.retention_eligibility()}
        for receipt in frozen.receipts:
            decision = decisions[receipt.input_version_id]
            assert not decision.eligible and frozen.build_id in decision.dashboard_build_ids
            assert frozen.build_id not in decision.snapshot_ids


def test_native_frozen_recovery_uses_exact_dependencies_without_latest(adapter_case):
    case = adapter_case
    with pinned_case(case) as (lease, held):
        with lease.gate():
            frozen = case.builds.freeze(lease.record, case.actor, held)
    # Recovery accepts no selector; exact frozen receipts/versions are reopened.
    with pinned_case(
        case,
        record=case.builds.get(frozen.build_id, case.actor),
        receipts=frozen.receipts,
        dependencies=frozen.dependencies,
    ) as (_, held):
        assert held.bundle.manifest.cutoff_utc == frozen.cutoff_utc
        with case.repository._engine.begin() as connection:
            held.attest(connection)


def test_native_62_unit_initial_selection_and_full_pin_union(adapter_case):
    case = adapter_case
    assert len(case.receipts) == 62, "controller must prepare the exact full union case"
    with case.leases.hold(case.record) as lease:
        selected = MySqlDashboardInitialSelection(
            case.repository, reauthorize=case.identity, clock=case.clock
        ).select(case.scope, case.actor)
        lease.checkpoint()
        authority = DashboardFixedInputAuthority(
            case.repository, reauthorize=case.identity, clock=case.clock
        )
        with authority.hold_exact(case.scope, selected, case.actor, None, lease=lease) as held:
            assert len(held.bundle.manifest.inputs) == 62
            with lease.gate():
                with case.repository._engine.begin() as connection:
                    held.attest(connection)
