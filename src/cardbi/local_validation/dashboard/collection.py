"""One durable phase per tick. No source executor or runtime startup capability."""

from datetime import datetime
from cardbi.contracts.access import Principal
from cardbi.contracts.report_input import SnapshotContractError, _utc
from cardbi.local_validation.contracts import LocalErrorCode, LocalJobState
from cardbi.local_validation.control_contracts import ControlKind, ControlState
from cardbi.local_validation.ports import LocalActorAuthority, LocalWebControls, LocalWebQueries
from cardbi.local_validation.repository import LocalRepositoryError, _fail
from .contracts import CollectionSpec, CollectionState, CollectionStatus
from .collection_contracts import authorize, local_spec, payload_digest, phase_key
from .collection_ports import Collections, SourceJobs, OfflineBuilds
from .collection_repository import validate_plan_binding
from .health import WorkerHealth
from .publication_contracts import BuildRecord, CommitUnknown, scope_digest


class CollectionService:
    def __init__(self, repository: Collections) -> None:
        self._repository = repository

    def submit(
        self, spec: CollectionSpec, actor: Principal, key: str, correlation_id: str
    ) -> CollectionStatus:
        authorize(actor, spec.scope.institution_ids)
        payload_digest(spec)
        return self._repository.submit(spec, actor, key, correlation_id).status()

    def get(self, request_id: str, actor: Principal) -> CollectionStatus:
        authorize(actor, ())
        return self._repository.get(request_id, actor).status()


class CollectionPump:
    def __init__(
        self,
        repository: Collections,
        controls: LocalWebControls,
        queries: LocalWebQueries,
        jobs: SourceJobs,
        authority: LocalActorAuthority,
        health: WorkerHealth,
        builds: OfflineBuilds | None = None,
    ) -> None:
        self._repo, self._controls, self._queries, self._jobs = repository, controls, queries, jobs
        self._authority, self._health, self._builds = authority, health, builds

    def tick(self, now: datetime) -> bool:
        _utc(now)
        claim = self._repo.claim(now)
        if claim is None:
            return False
        record = claim.record
        try:
            actor = self._authority.current_principal(record.actor_ref)
            if actor.actor_ref != record.actor_ref:
                _fail(LocalErrorCode.UNAUTHORIZED, 403)
            authorize(actor, record.spec.scope.institution_ids)
            if record.job_id is None and now >= record.consent_expires_at:
                self._repo.fail(claim, CollectionState.EXPIRED, LocalErrorCode.PLAN_EXPIRED)
                return True
            ready = self._health.attest(actor, now)
            if ready.binding != record.binding:
                _fail(LocalErrorCode.PLAN_STALE)
            if record.control_id is None:
                control = self._controls.submit_preview(
                    local_spec(record.spec),
                    actor,
                    phase_key(record.request_id, "preview"),
                    record.correlation_id,
                )
                if control.kind is not ControlKind.PREVIEW:
                    _fail(LocalErrorCode.PLAN_STALE)
                self._repo.advance(claim, CollectionState.PLANNING, control_id=control.request_id)
                return True
            if record.plan_id is None:
                control = self._queries.get_control(record.control_id, actor)
                if (
                    control.request_id != record.control_id
                    or control.kind is not ControlKind.PREVIEW
                ):
                    _fail()
                if control.state in (ControlState.QUEUED, ControlState.PROCESSING):
                    self._repo.advance(claim, CollectionState.PLANNING)
                    return True
                if (
                    control.state is not ControlState.COMPLETED
                    or not control.completion_recorded
                    or control.plan_id is None
                ):
                    state = (
                        CollectionState.UNKNOWN
                        if control.state is ControlState.UNKNOWN
                        else CollectionState.EXPIRED
                        if control.state is ControlState.EXPIRED
                        else CollectionState.FAILED
                    )
                    self._repo.fail(
                        claim, state, control.safe_error or LocalErrorCode.SOURCE_INCOMPLETE
                    )
                    return True
                plan = self._queries.get_plan(control.plan_id, actor)
                validate_plan_binding(record, plan)
                self._repo.advance(claim, CollectionState.PLANNING, plan_id=plan.plan_id)
                return True
            if record.job_id is None:
                plan = self._queries.get_plan(record.plan_id, actor)
                validate_plan_binding(record, plan)
                self._repo.confirm(claim, plan, actor)
                return True
            job = self._jobs.inspect_job(record.job_id, actor)
            if (
                job.job_id != record.job_id
                or job.plan_id != record.plan_id
                or job.actor_ref != record.actor_ref
                or job.request != local_spec(record.spec)
            ):
                _fail(LocalErrorCode.PLAN_STALE)
            if job.state in (LocalJobState.QUEUED, LocalJobState.RUNNING):
                self._repo.advance(claim, CollectionState.RUNNING)
                return True
            if job.state is not LocalJobState.SUCCEEDED:
                self._repo.fail(
                    claim,
                    CollectionState.UNKNOWN
                    if job.state is LocalJobState.UNKNOWN
                    else CollectionState.FAILED,
                    job.safe_error
                    or (
                        LocalErrorCode.CANCELLED
                        if job.state is LocalJobState.CANCELLED
                        else LocalErrorCode.SOURCE_FAILED
                    ),
                )
                return True
            if (
                job.snapshot_id is None
                or job.publication_receipt_id is None
                or tuple(unit.reuse_key.launch_key for unit in job.units) != job.request.launch_keys
                or any(unit.input_receipt is None for unit in job.units)
            ):
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            if self._builds is None:
                self._repo.advance(
                    claim, CollectionState.RUNNING, error=LocalErrorCode.DIMENSIONS_NOT_READY
                )
                return True  # explicit pending integration, no fake build/snapshot
            key = phase_key(record.request_id, "build")
            if record.build_id is None:
                build = self._builds.find(actor, key)
                if build is None:
                    try:
                        build = self._builds.submit(
                            record.spec.scope,
                            tuple(unit.input_receipt for unit in job.units if unit.input_receipt),
                            actor,
                            job.job_id,
                            key,
                        )
                    except (LocalRepositoryError, CommitUnknown) as error:
                        if (
                            isinstance(error, LocalRepositoryError)
                            and error.code is not LocalErrorCode.COMMIT_UNKNOWN
                        ):
                            raise
                        build = self._builds.find(actor, key)
                        if build is None:
                            _fail(LocalErrorCode.COMMIT_UNKNOWN)
                self._check_build(build, record.actor_ref, record.spec.scope)
                self._repo.advance(claim, CollectionState.RUNNING, build_id=build.build_id)
                return True
            build = self._builds.get(record.build_id, actor)
            self._check_build(build, record.actor_ref, record.spec.scope)
            if build.build_id != record.build_id:
                _fail()
            if build.state in ("queued", "running"):
                self._repo.advance(claim, CollectionState.RUNNING)
                return True
            if build.state != "succeeded":
                self._repo.fail(
                    claim,
                    CollectionState.UNKNOWN if build.state == "unknown" else CollectionState.FAILED,
                    LocalErrorCode.COMMIT_UNKNOWN
                    if build.state == "unknown"
                    else LocalErrorCode.QUALITY_FAILED,
                )
                return True
            receipt = self._builds.publication(build.build_id, actor)
            if receipt is None:
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            receipt.__post_init__()
            if (
                receipt.build_id != build.build_id
                or receipt.actor_ref != record.actor_ref
                or receipt.scope_sha256 != scope_digest(record.spec.scope)
                or receipt.snapshot_id != build.snapshot_id
                or receipt.published_at_utc > now
            ):
                _fail(LocalErrorCode.COMMIT_UNKNOWN)
            self._repo.complete(claim, receipt)
        except LocalRepositoryError as error:
            if error.code is LocalErrorCode.LEASE_LOST:
                return True
            state = (
                CollectionState.UNKNOWN
                if error.code is LocalErrorCode.COMMIT_UNKNOWN
                else CollectionState.EXPIRED
                if error.code is LocalErrorCode.PLAN_EXPIRED
                else CollectionState.FAILED
            )
            self._repo.fail(claim, state, error.code)
        except CommitUnknown:
            self._repo.fail(claim, CollectionState.UNKNOWN, LocalErrorCode.COMMIT_UNKNOWN)
        except SnapshotContractError:
            self._repo.fail(claim, CollectionState.FAILED, LocalErrorCode.QUALITY_FAILED)
        return True

    @staticmethod
    def _check_build(build: BuildRecord, actor_ref: str, scope: object) -> None:
        if (
            type(build) is not BuildRecord
            or build.actor_ref != actor_ref
            or build.scope != scope
            or build.state not in ("queued", "running", "succeeded", "failed", "unknown")
        ):
            _fail(LocalErrorCode.PLAN_STALE)
