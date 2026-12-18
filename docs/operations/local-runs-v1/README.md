# NONFORMAL observed-file run ledger v1

用户启动、看板操作、重试、实际部署和验收边界见[本机运行手册](runbook.zh-CN.md)。

This ledger records local observed-file work only. `ready` means an explicitly
NONFORMAL report artifact is ready; it never means complete ODS coverage, formal
qualification, a committed input version, or publication. No paths, source rows,
credentials, CLI commands or exception messages belong in these relations.

## Integration API

Import explicitly from `cardbi.local_validation.dashboard.local_runs.repository`:
`LocalRunRepository` (alias `Repo`). The package initializer is inert. Construction
accepts `(engine, clock=None)` and performs no I/O. It configures a REPEATABLE READ
engine view without connecting. Clock returns an aware UTC datetime.

- `submit(actor, specdict, key, retry_of=None) -> dict`: exact keys `start_date`,
  `end_date`, `institution_ids`, `accepted_once=True`. Canonical ISO dates, the
  existing seven-day/14-unit policy, two approved institutions, frozen dates and
  completed-day rules apply. Same actor/key/body returns the same units. A different
  body or retry parent is rejected. Retry requires an actor-owned failed/unknown
  parent with exactly the same scope. It creates new pending units with separate
  attempt IDs; no reserved or unknown unit is silently replayed.
- `get(run_id, actor) -> dict`, `list(actor) -> tuple[dict, ...]`: admin and current
  institution scope required; actor-owned records only, latest 20. Public dates
  and timestamps are ISO strings; owner, fence and lease expiry are omitted.
- `claim(worker_id, lease_seconds=60) -> dict | None`: default lease 60 seconds,
  allowed 5–300. Locks one expired running row and one queued row with SKIP LOCKED.
  Expired running becomes unknown, reserved units become unknown and retain slots.
  A queued confirmation at least 600 seconds old fails PLAN_EXPIRED without launch.
  Claimed dictionaries include owner/fence/lease expiry and native date/datetime
  values. The worker must heartbeat independently during source/file/report work.
- `renew(run_id, owner, fence) -> bool`: verifies current, unexpired ownership;
  retains the claim's lease duration. Never revives expiry or terminal state.
- `reserve_launch(attempt_id, owner, *, fence=None) -> dict`: pending only, one
  active institution/day slot. Returns unit fields plus `reserved_at_utc`,
  `run_created_at_utc`, owner/fence. Acknowledge this durable reservation before
  invoking any source operation. A repeated reservation is refused.
  A root run also refuses launch if another ledger unit for the same institution/day
  previously reserved source and is failed/unknown, including after slot release.
  Explicit actor-owned parent retry is required. This check uses a current locking
  read before updating the pending unit; the active-slot unique constraint still
  applies to explicit retries. Legacy evidence guards remain the parent's responsibility.
- `event(attempt_id, owner, action) -> None`: leased reserved unit only. Existing
  LocalLaunchKind values `reserved`, `contained`, `resumed`, `cleanup` are accepted.
- `finish_unit(attempt_id, owner, *, state, raw_sha256=None,
  reused_attempt_id=None, safe_error=None, cleanup_confirmed=False,
  confirmed_cleanup=None, fence=None) -> None`: state ready/reused/failed/unknown.
  Success requires a hash and confirmed cleanup. Unknown always retains its slot;
  failed with unconfirmed cleanup retains its slot. Ready/reused/failed clears a
  slot only with confirmed cleanup. For uncertain cleanup use unknown so explicit
  reconciliation can release it. Terminal units cannot be rewritten.
- `reuse_existing(attempt_id, owner, *, source_attempt_id, raw_sha256, fence)`:
  worker-only trusted-file handoff, pending unit only. The caller must authenticate
  original actor, institution/day, account/binding, bytes and cleanup with the
  strict file loader first. This can reference a legacy attempt absent from these
  tables, without rewriting its evidence. It does not reserve or launch source.
- `finish_unit(state='reused')` verifies the separate prior-unit link and uses
  `(prior.reused_attempt_id or prior.attempt_id)` for the actual artifact identity.
- `release_unknown(attempt_id, actor_ref, *, containment_verified,
  active_process_count)`: worker-only, immediately after a fresh native inspection
  of the exact attempt. Requires true containment, integer zero processes, matching
  old actor, unknown unit and terminal run. Only clears the slot and appends audit;
  the old failure and unknown state remain. The arguments are not proof by
  themselves; retain the authenticated native proof in the parent's evidence store.
- `finish_run(run_id, owner, fence, *, state, report_id=None, safe_error=None)`:
  leased ownership required. Ready requires an opaque 64-hex report ID and every
  unit ready/reused with no active slot. No reserved unit may be abandoned; finish
  it as unknown first. Only closed LocalErrorCode values are accepted as errors.

The public run dictionary contains `run_id`, `actor_ref`, `window_start`,
`window_end`, `institution_ids`, `state`, `created_at_utc`, `updated_at_utc`,
`report_id`, `safe_error`, `parent_run_id`, `units`, `nonformal=True`,
`coverage='unverified'`, `authoritative_total=None`. Unit keys are `unit_id`,
`run_id`, `attempt_id`, `institution_id`, `business_date`, `state`,
`prior_attempt_id`, `reused_attempt_id`, `raw_sha256`, `safe_error`,
`reserved_at_utc`, `source_slot`.

## DDL and privilege window

Local migration head is now **20261105_l06**, after **20261026_l05**. Apply
`local_migrations/versions/20261105_l06_local_runs.py` using the existing validated,
injected MySQL 8.4 Alembic connection. Upgrade requires the exact l05 version and
the complete compatible l01–l05 baseline, validates all surviving new tables
before DDL, creates only the three ledger tables and their authored indexes, then
validates their final shapes. An interrupted upgrade can complete only missing
authored secondary indexes; incompatible unnamed FKs are not silently repaired.
Alembic performs revision stamping. Update the worker's exact inventory/grant/head
qualification to l06 before enabling it; adding tables alone is insufficient.

The three FKs are explicitly named `fk_ldunit_run`, `fk_ldevent_run`,
`fk_ldevent_unit`. The unit scope unique key covers the unit run FK;
`ix_ldevent_run` covers event run and `ix_ldevent_unit` covers event unit. The
unchanged l03 strict validator recognizes only those authored final index shapes.
Lease bounds and raw-hash state checks use the historical closed CHECK grammar,
with no BETWEEN or NOT IN extension. Empty-only downgrade validates the baseline
and all survivors, then refuses every DROP if **any** of the three tables has a
row, including events/unknown tombstones. It never deletes evidence.

`create-tables.sql` is compiled from the three-table metadata for MySQL 8.4 as a
review/diagnostic artifact. Deploy via the l06 migration, rather than running this
file and manually stamping a head. Use existing migration/admin authority only on
`127.0.0.1:3307/cardbi_local_validation`. Nothing auto-creates tables. No existing
schema, RAW evidence or report pointer is modified. Do not run DDL inside a worker
or control transaction. The separate SQL file contains only these three CREATE
TABLE statements and their indexes (plus the explicit database selection).

`grants.sql` contains only incremental privileges on these tables for existing
accounts, with the host identity used by the checked-in local deployment grants
(`172.22.0.1`). Confirm that identity against the actual deployment before applying;
no account creation, password change, global grant, DELETE or runtime DDL is needed.
Control has no unit UPDATE privilege. Read has no writes. Only worker can reserve,
finish, reuse or reconcile a unit. Worker cannot insert new runs/units.

The repository enforces **REPEATABLE READ** through engine execution options.
Configure **InnoDB**, UTC and strict SQL mode, with
bounded connection/pool/statement/lock timeouts as for the existing local console.
The active queue limit of 20 relies on next-key locking of the active-state index
range in REPEATABLE READ; do not deploy with READ COMMITTED. Concurrent admission
can deadlock; the whole transaction rolls back and surfaces a safe COMMIT_UNKNOWN,
never an automatic source retry. Re-query by the same idempotency key to resolve
an ambiguous submission. Runtime methods perform no transaction retries.

Check the tables, indexes, FK/check constraints and exact grants after deployment.
Before rollback stop admission/workers, retain/export these audit tables and
unknown cleanup tombstones, and leave the three tables in place. Do not drop them
or clear source slots merely to unblock a launch. No data migration into ODS or
formal publication exists.

## Validation limits

Source-free unit tests exercise SQL compilation, safe dictionaries, admission,
ownership, source-slot retention, explicit reuse and cleanup ports using scripted
connections. They do not prove real InnoDB contention, isolation or grants. Parent
deployment must run the approved MySQL checks before enabling collection. No DB,
CLI or source was accessed while preparing this slice.
