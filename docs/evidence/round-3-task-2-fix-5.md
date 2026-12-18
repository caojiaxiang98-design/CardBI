# Round 3 Task 2 — fix round 5/5

Base: `1ab1ea7`. This record covers the four final review findings and synthetic
verification only. It is not formal P0 execution or Round 3 acceptance.

## Finding closure

| Finding | Production change | Regression evidence |
| --- | --- | --- |
| Cached intent outlives authorization | Extract the existing current-authority SQL into `validate_p0_current_authorization`; both intent issuance and the narrow `validate_p0_source_start` call it. Start holds the existing source lease transaction while locking source scope → P0 units → campaign and validating all earlier chains, current halt chronology, exact continuation and latest approval. Immutable discovery is checked against a current locking read. | Cached unknown/superseded/halt-time/foreign-chain cases and real old-RR unknown/superseded cases reject before the runner and create no new attempt. |
| Campaign-wide source failure reclassification | The shared authoritative chain gate rejects the explicitly mapped source error codes in P0 Contract v1. Operator reason cannot replace actual attempt evidence. | Authentication failure initially allowed continuation/next intent (RED). Final test exercises all 17 mapped codes against all four existing unit-local classifications; timeout/count controls retain later-unit eligibility. |
| First cancellation attempt | Require `AttemptKind.SOURCE` together with source/retry ordinals 1/1 for P0. | First cancellation initially reached the runner (RED); final regression rejects before runner/attempt insertion. Ordinary Round 2 policy remains unchanged. |
| Exact attempt under an old RR snapshot | Final exact reread after `INSERT IGNORE` uses `FOR SHARE`. | Two real MySQL connections establish an old RR snapshot before a concurrent identical durable attempt commits. RED was `NoResultFound`; GREEN returns the same attempt ID with exactly one row. READ COMMITTED is a control. |

The scope lookup uses `ix_p0_campaign_unit_batch`, exact case-sensitive collated
parameters and a two-row ambiguity bound. The intent lookup uses its named unique
campaign/ordinal key. Installed scope/current-authority/start SQL is explained at
selective synthetic volume; scope work is bounded by the frozen fourteen units.
Only collector receives the narrow start procedure's EXECUTE. Internal
scope/current-authority routines remain definer-only; table mutation grants are
unchanged. Exact schema/routine inventory, rollback protection and the operational
contract/runbook are updated.

## Observed RED and preliminary GREEN

- Initial test setup errors (missing test-only sleeper, duplicate synthetic approval,
  and an invalid control-state mutation) were corrected and are not counted as RED.
- Valid RED: six cached-authority cases, first cancellation, and scope plan failed
  in one run (8 failures, 339.82 seconds). The old scope query scanned 3,598 rows.
- Earlier valid RED: authoritative authentication accepted continuation and next
  intent; the RR exact reread raised `NoResultFound`. RC control passed.
- Initial focused GREEN: 14 passed in 539.97 seconds.
- Strengthened installed-SQL plan and converged privilege gates: 2 passed in
  224.23 seconds. The final matrix additionally exercises the expanded code/cause
  coverage and the existing concurrency/recovery/migration suites.

## Verification scope and incidents

All intended MySQL gates use synthetic `cardbi_test` on `127.0.0.1:3307`.
Privilege gates use fresh test-only principals and the actual convergence program
rewritten to the test schema. No formal SmartBI request or external source data is
part of this work; `.env` and `.idea` are not edited.

The broad offline command `python -m pytest tests/unit tests/contract -q` reported
1,285 passed, 12 skipped and four failures in 436.01 seconds:

- `test_temporary_cli_home_creates_a_new_directory_per_attempt`;
- `test_temporary_cli_home_does_not_consult_personal_profile`;
- hostile wrapper institution event;
- hostile wrapper date event.

The wrapper cases passed on isolated replay. The two native credential cases still
failed. An unchanged Windows ACL boundary independently timed out on its first
synthetic directory operation (13.792 seconds against its existing 10-second
budget). No timeout or ACL policy was relaxed. Diagnostic files and the empty
diagnostic directory were removed. These failures remain disclosed and do not
count as a green full offline suite.

A supplemental initializer suite was mistakenly included in parallel. Its live
post-migration case read the development head and partially revoked development
runtime/test-definer grants before failing on a routine absent from that older
installed schema. Its separate synthetic empty-install case also created a
temporary instance outside the intended test endpoint. The suite completed cleanup
of that instance; the exact base-commit grant program restored the original runtime
grants, and only the test definer privileges needed for the matrix were restored.
No development business rows/schema were changed. The contaminated matrix stopped
at 13 passed with a registration failure and teardown errors caused by missing
definer EXECUTE. Empty residual test P0 objects were removed and the matrix was
restarted. The initializer suite is excluded from final scoped acceptance.

## Final gates and self-review

The first final scoped matrix passed 25 tests in 1,050.25 seconds. A subsequent
independent review identified two uncovered runtime paths: unknown-commit recovery
could accept an exact attempt without rechecking current P0 authority, and the
target source lease was locked before the campaign's ordered source scope. Both
new regressions failed against that implementation, then passed after the source
start and recovery paths were made to share the ordered current-authority gate.

The expanded matrix then passed 29 tests in 1,223.65 seconds. A final lock review
found that the stored procedure still took shared source locks before the client
requested the target lease lock. The installed-procedure assertion failed RED;
the procedure now takes the complete source scope `FOR UPDATE` in stable order.
A real two-connection smoke test and exact procedure-definition assertion pass.
MySQL consequently requires update privilege for the locking read; the locked,
non-login definer received only `UPDATE(updated_at_utc)`, and the converged-role
test proves that no table-wide UPDATE was added.

On the final tree, the core closure matrix passed ten tests; the converged-role
test then passed separately after its test-program variable substitution was
updated. The full offline unit/contract run reported 1,286 passed, 12 skipped and
three Windows timing/ACL-sensitive failures; all three exact nodes passed together
on immediate isolated replay (3 passed in 6.50 seconds). Ruff format/check and
mypy remained green.

The development database preflight found zero P0 rows, source units, attempts,
packages, and input versions. It is therefore eligible for the documented
pre-freeze 08→07→final-08 rebuild. That rebuild completed successfully and left
head `20261008_08`, zero protected rows, the five-column batch index, both new
definer procedures, exclusive ordered scope locks, collector-only source-start
EXECUTE, and no ingestion source-start EXECUTE. Provisioning now runs the existing
schema preflight before identity bootstrap can revoke any role; final grant
convergence repeats the check after migration. The one intermediate permission
failure (locking read denied to the test definer) was retained as RED evidence and
closed by the exact single-column grant above.

Grant convergence also restores the locked definer's synthetic `cardbi_test`
privileges after account-wide revoke. A pre-fix provisioning pass removed those
test-only privileges and left an empty test schema after teardown failed; aggregate
counts confirmed no test evidence, the dedicated `cardbi_test` database alone was
recreated, and the final matrix was rerun. Development evidence and every other
database remained untouched.

## Post-review launch-boundary and installed-schema closure

The final independent review at `bafa852` reported four Important findings and one
Minor documentation finding. Each was reproduced or converted into a failing
regression before implementation:

- the actual contained-child launch boundary now repeats the ordered current P0
  authorization check before locking the target source unit and attempt; approval
  replacement or continuation drift after start/recovery but before child creation
  leaves the child-create count at zero;
- a command-builder `ValueError` is recorded as the existing campaign-wide
  `SMARTBI_BATCH_MISMATCH` code before source activation, while unrelated command,
  parser and workspace boundary errors remain safely redacted internal failures;
- the converged-role test removes the separate auxiliary-test-database broad grants
  instead of mapping them onto the schema under test, then inventories complete
  effective table, column and procedure privileges for the locked definer;
- revision-08 preflight now checks the exact five-column batch-index shape, exact
  security type and definer, SQL data access, and SHA-256 identities of the three
  authorization routines. A same-named routine with the historical shared-lock
  body is refused before the provisioning revoke marker;
- the source-start routine comment now documents the actual global-scope then
  source-lease lock order.

The two implementation slices observed 12 expected schema-preflight failures plus
six expected runtime/privilege failures. Their final focused results were 17/17
schema-preflight tests, 53/53 SmartBI service tests, 13/13 combined authorization
and launch-transaction tests, and 3/3 converged-role controls. The offline
unit/contract suite reported 1,295 passed and 12 skipped. An independent combined
replay on the merged worktree passed 70/70 service/preflight tests and 15/15
selected MySQL authorization/launch tests. Ruff, mypy, shell syntax and diff checks
are run again before commit.

The development database census immediately before the controlled rebuild was
head `20261008_08` with zero extraction attempts, packages, P0 campaigns, intents,
managed-node approvals and continuation audits. The first downgrade command used
the plan shorthand `20261008_07`, which Alembic rejected before changing schema;
the exact migration parent is `20261007_07`. Downgrade to that parent and the full
preflight/bootstrap/upgrade/final-grant provisioning sequence then succeeded. The
installed head is again `20261008_08`, all protected counts remain zero, and the
three installed routine fingerprints exactly match the pinned preflight values.
No formal SmartBI request, source row, credential, host-3306 operation or other
project database was involved.

## Final approval-binding and reproducible-maintenance closure

The final review after `26a9519` found four Important issues and one Minor issue.
The implementation now binds every execution intent to the exact latest approval
token and readiness digest, revalidates that binding for first-unit and all-prior-
complete launches, and treats only the four explicitly approved transient SmartBI
codes as continuation-safe. Unknown, authentication, authorization, schema and
other campaign-wide failures remain fail-closed. The final preflight inventories
all eighteen P0 routines, their definer/security/data-access metadata, the exact
batch index, and pinned SHA-256 definitions for the four authorization routines.

The test identity no longer has `SET_ANY_DEFINER` or production-definer rights.
Alembic tests rewrite only their supplied `cardbi_test` connection to
`DEFINER=CURRENT_USER`, and the disposable test schema now cleans P0 children
before approval parents and Round 2 objects. Campaign tests explicitly prepare
approval evidence where required; no-approval negative tests call the repository
directly and continue to prove rejection.

The empty development-schema rebuild exposed two bootstrap permissions that were
missing from the documented downgrade path. Both failures occurred while calling
`assert_p0_downgrade_safe`, before the first DDL. Bootstrap now conditionally
restores only migration EXECUTE, locked-definer EXECUTE on that routine, and
locked-definer SELECT on the seven tables read by the routine. It grants no
database-wide SELECT and safely skips these statements when the routine does not
exist. Static regressions first failed for each missing permission, then passed;
the live empty `cardbi_dev` downgrade reached exact parent `20261007_07`, and the
standard provisioning sequence returned it to `20261008_08`.

Final evidence on the resulting tree:

- `test_p0_campaign.py`: 51 passed in 601.13 seconds;
- `test_migrations.py`: 47 passed in 965.13 seconds;
- `test_p0_current_authorization.py`: 71 passed in 1,922.17 seconds;
- preflight, test-identity, privilege and initializer matrix: 143 passed in
  246.38 seconds;
- offline unit/contract suite: 1,295 passed and 12 skipped in 135.48 seconds;
- Ruff format/check, mypy over 52 source files, both shell syntax checks and
  `git diff --check` passed.

Installed `cardbi_dev` is head `20261008_08`; extraction attempts, packages, input
versions, P0 campaigns, intents, approvals and continuation audits are all zero,
and final schema preflight succeeds. The formal SmartBI request count remains zero.

## Approval-replacement and failed-attempt fail-closed closure

The next fresh independent review of `3da51d4` reported zero Critical, three
Important and zero Minor findings. All three were reproduced before correction:

- a direct stored-procedure caller could present a replacement approval token and
  recover an intent still bound to the superseded approval;
- a failed source attempt with a NULL `safe_error_code` passed the continuation
  chain gate even though only four explicit transient codes are approved;
- the converged-role fixture did not replace the actual routine definer and could
  therefore pass while exercising the broad test identity rather than the locked
  ephemeral definer.

Intent recovery now discovers the existing intent token before the shared current-
authorization gate and validates that immutable binding. A new intent still uses
the supplied token. The affected-chain gate now accepts exactly either an extracted
attempt with no error code or a failed attempt with one of the four approved
transient codes; failed/NULL is fail-closed. The role fixture rewrites the complete
`CREATE DEFINER=user@host` clause and asserts that every P0 routine uses the
restricted ephemeral definer. Query-plan setup also records the required approval,
binds the execution intent, and the shared disposable-schema cleanup removes P0
children before their parents.

Observed RED evidence comprised the three review reproductions. Focused GREEN
evidence was 3/3 review regressions, 107/107 affected-chain/completed-chain/
preflight cases, and 4/4 bounded query-plan tests. The complete post-fix gates were:

- `test_p0_current_authorization.py`: 72 passed in 1,384.76 seconds;
- `test_p0_campaign.py`: 51 passed in 887.32 seconds;
- `test_migrations.py`: 47 passed in 901.93 seconds;
- preflight, test-identity, privilege and initializer matrix: 143 passed in
  194.41 seconds;
- offline unit/contract suite: 1,295 passed and 12 skipped in 103.07 seconds;
- Ruff format/check, mypy over 52 source files, shell syntax and diff checks passed.

Because the routine body and pinned fingerprint changed, the development database
was censused again before installation. It was at `20261008_08` with extraction
attempts, packages, input versions, campaigns, intents, approvals and continuation
audits all exactly zero. The controlled empty-schema downgrade reached exact parent
`20261007_07`; the standard provisioning wrapper then installed the new revision
08 and converged grants. Final schema preflight succeeds, the same protected counts
remain zero, and no formal SmartBI request, host-3306 operation or other project
database was involved.

The fresh read-only `gpt-6.1-sol` review of `3da51d4..453d7b2` reported
zero Critical, zero Important and zero Minor findings. It independently confirmed
all three prior findings closed, found no adjacent lock-order, uniqueness,
migration-round-trip, cleanup-order, query-plan or pinned-fingerprint regression,
and explicitly allowed Task 2 acceptance. That static conclusion is paired with
the runtime, migration and installed-schema evidence above; it is not a Task 7
`READY` decision and authorizes no formal source request.
