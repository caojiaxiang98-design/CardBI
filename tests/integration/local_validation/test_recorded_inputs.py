"""Controller-only native synthetic source -> concrete held provider -> MySQL.

No SQL runs at collection. Synthetic ACL facts are not production ACL acceptance.
Uses the existing exact-endpoint/schema guards; no alternate database identity.
"""

from dataclasses import replace
from datetime import UTC, datetime
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Engine, func, select

from cardbi.contracts.report_input import DateWindow
from cardbi.local_validation.contracts import LocalReportSpec, LocalRunContext, LocalUnit
from cardbi.local_validation.input_repository import MySqlLocalInputRepository
from cardbi.local_validation.local_source_artifacts import LocalSourceArtifactStore
from cardbi.local_validation.repository import LocalRepositoryError, MySqlLocalJobRepository
from cardbi.local_validation.schema import local_input_version, local_job, local_source_attempt
from cardbi.local_validation.source import PersonalLocalSourceRunner
from cardbi.local_validation.source_authority import RecordedLocalInputSourceAuthority
from cardbi.local_validation.storage import LocalAclEvidence
from cardbi.warehouse.inputs import validate_fixed_inputs
from tests.helpers.local_validation import filters, principal
from tests.integration.local_validation.conftest import synthetic_plan
from tests.unit.local_validation.test_source import protected_facts
from tests.unit.local_validation.test_source_authority import native_source_case
from tests.unit.local_validation.test_storage import abundant_space

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "nt", reason="actual Windows synthetic source child"),
]


@pytest.mark.parametrize("denial", ["raw", "acl"])
def test_recorded_inputs_native_commit_read_replay_and_authority_denial(
    local_schema: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denial: str
) -> None:
    _, template, _, _, child, _, settings = native_source_case(tmp_path)
    key = template.reuse_key.launch_key
    window = DateWindow(key.business_date, key.business_date)
    scoped_filters = replace(filters(window), institution_ids=(key.institution_id,))
    request = LocalReportSpec(window, None, scoped_filters.institution_ids, scoped_filters)
    plan = replace(
        synthetic_plan(),
        request=request,
        binding_generation=template.reuse_key.binding_generation,
        artifact_sha256=template.reuse_key.artifact_sha256,
        capability_sha256=template.reuse_key.capability_sha256,
        policy=settings.policy,
        units=(LocalUnit(uuid4().hex, template.reuse_key, 0),),
    )
    ledger = MySqlLocalJobRepository(local_schema)
    plan = ledger.save_plan(plan)
    ledger.confirm_plan(plan.plan_id, plan.plan_sha256, principal(), "recorded-input-confirm")
    job = ledger.claim("recorded-input-worker", datetime.now(UTC))
    assert job is not None and len(job.units) == 1 and job.units[0].attempt is not None
    assert job.owner_token is not None and job.lease_expires_at_utc is not None
    attempt = job.units[0].attempt
    context = LocalRunContext(
        job.owner_token,
        job.fencing_token,
        "recorded-input-correlation",
        job.lease_expires_at_utc,
        settings.policy,
    )
    acl_revoked = False

    def acl_reader(path: Path) -> LocalAclEvidence:
        fact = protected_facts(path)
        assert isinstance(fact, LocalAclEvidence)
        return replace(fact, untrusted_writers=True) if acl_revoked else fact

    runner = PersonalLocalSourceRunner(
        settings,
        ledger,
        cancellation_requested=lambda: False,
        lease_valid=lambda: True,
        process_supervisor=child,
        artifact_store=LocalSourceArtifactStore(settings, acl_reader=acl_reader),
        acl_reader=acl_reader,
        free_bytes=abundant_space,
    )
    evidence = runner.run(attempt, context)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("offline source replay"))
    # Worker stage setup only; this case does not establish Task7 HTTP assembly.
    with local_schema.begin() as connection:
        connection.execute(
            local_job.update()
            .where(local_job.c.job_id == job.job_id)
            .values(stage="input_committing")
        )
    # Fresh producer reader: persisted authority, not runner memory or filename lookup.
    store = LocalSourceArtifactStore(settings, acl_reader=acl_reader)
    authority = RecordedLocalInputSourceAuthority(
        artifact_store=store, acl_reader=acl_reader, free_bytes=abundant_space
    )
    repository = MySqlLocalInputRepository(
        local_schema,
        source_authority=authority,
        current_reuse_key=lambda launch: replace(template.reuse_key, launch_key=launch),
        worker_context=lambda: context,
    )
    trusted_attempt = repository.lookup_attempt(attempt.attempt_id)
    with store.hold_recorded(trusted_attempt) as (_, held):
        original_path = held.reserved_output.path  # Public held API, never a guessed filename.
    with authority.hold(trusted_attempt) as candidate:
        assert candidate.evidence == evidence
        assert candidate.raw_count == candidate.accepted_count == 1
    receipt = repository.commit(candidate)
    bundle = repository.read_fixed((receipt,))
    validate_fixed_inputs(bundle)
    assert len(bundle.rows) == 1 and bundle.rows[0].record.merchant_id == "0003"
    assert bundle.rows[0].committed_at_utc == receipt.committed_at_utc
    assert bundle.rows[0].observed_at_utc == evidence.finished_at_utc
    assert repository.commit(candidate) == receipt
    assert repository.read_fixed((receipt,)) == bundle
    if denial == "raw":
        original_path.write_bytes(b"synthetic-corruption")
    else:
        acl_revoked = True
    with pytest.raises(LocalRepositoryError):
        repository.read_fixed((receipt,))
    with pytest.raises(LocalRepositoryError):
        repository.commit(candidate)
    with local_schema.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(local_input_version)) == 1
        assert connection.scalar(select(func.count()).select_from(local_source_attempt)) == 1
    assert child.counter.read_text() == "1"
