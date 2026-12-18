# ADR-0001: Managed Extraction and the RAW Consumption Boundary

**Status: Accepted**

**Accepted: 2026-09-22 by the project owner**

## Context

CardBI needs a reproducible batch source without making production acquisition depend on a
developer's personal computer, login session, local paths, or an embedded source client. The
currently approved source is the read-only SmartBI CLI, but its lifecycle, renewal, and runtime
host are operational dependencies that are not yet settled. Round 0 therefore establishes a
stable boundary that CardBI can enforce without contacting SmartBI or MySQL.

## Decision

- SmartBI CLI remains the currently approved read-only source.
- Source-specific acquisition is isolated behind the infrastructure-neutral `SourceExtractor`
  protocol. Round 0 defines the protocol; it does not implement or run a SmartBI adapter.
- RAW Package Contract v1 is the CardBI consumption boundary. CardBI accepts a package only after
  fail-closed validation of its completion marker, fixed paths, manifest, total size, data size,
  SHA-256 digest and sidecar, ordered CSV schema, status, and parsed row count.
- Production acquisition must run on a managed acquisition host. Acquisition from a personal
  computer or a personal login session is prohibited.
- The producer writes `COMPLETE` last and must stop changing or replacing package artifacts after
  it exists. RAW-store ACLs and ownership must then prevent same-privilege mutation. The verifier
  protects the verification interval, not the package forever: on Windows it retains handles that
  deny writes and deletion; on POSIX it uses no-follow opens and repeated handle/path checks.
- Changing the production source mode requires a separate ADR that is explicitly accepted by the
  user. An official API, direct SmartBI RMI, and approved file delivery are not approved by this
  decision.

## Alternatives considered

- **Official SmartBI API or formal internal interface:** potentially the strongest long-term
  source, but unapproved until its contract, ownership, access, and service expectations are
  recorded in a separate accepted ADR.
- **Direct SmartBI RMI:** rejected as a current production path because it lacks a stable approved
  contract and would couple CardBI to an internal protocol. It remains unapproved.
- **Approved file delivery:** compatible with RAW Package Contract v1 in principle, but its
  delivery ownership, timing, security, and format controls require a separate accepted ADR.
- **Direct local CLI integration:** rejected for production because it depends on a personal
  computer/session and couples CardBI consumption to acquisition infrastructure.

## Consequences

- CardBI ingestion can be developed and verified offline against synthetic RAW packages.
- A source adapter can be replaced without changing the version-1 RAW consumer contract.
- A completed package fails closed if it is incomplete, oversized, modified, path-escaping,
  schema-inconsistent, or row-count-inconsistent.
- `SourceExtractor` has no SmartBI CLI, MySQL, FastAPI, or report dependency.
- Round 0 does not prove source availability, execute a SmartBI request, connect to MySQL, ingest
  production data, or approve a production adapter.
- On Windows, the suite exercises mandatory sharing locks. The POSIX-only mutation-detection test
  is intentionally skipped there; this is a platform selection, not missing Windows coverage.

## Security and privacy

- Runtime credentials belong in an approved secret provider or process environment and must not
  enter source control, package manifests, logs, or exception text.
- RAW storage requires least-privilege ACLs, controlled ownership, retention, audit, and a rule
  that producer access becomes non-mutating after `COMPLETE`.
- Contract paths are package-relative and fail closed on traversal, absolute paths, links, and
  Windows reparse points. Errors are translated so local paths and source parameters are not
  exposed.
- Tests and committed fixtures are synthetic. The masked PAN `411111******1111` is an explicit
  test fixture, not a production card value.

## Migration

1. Select the managed acquisition host and RAW storage implementation.
2. Establish service ownership, least-privilege identities, ACLs, retention, monitoring, and
   atomic delivery with `COMPLETE` written last.
3. Resolve SmartBI CLI deployment and renewal, then implement its adapter behind
   `SourceExtractor` in a later round.
4. Replay RAW Package Contract v1 into later ingestion and MySQL work without changing the source
   boundary.
5. Propose and accept a separate ADR before adopting another acquisition mode.

## Rollback

This proposed ADR changes no production runtime and makes no external request. Documentation can
be reverted without data migration. After adoption, rollback of an adapter or acquisition host
must leave accepted immutable RAW packages intact; CardBI can stop at the RAW boundary and resume
from the last trusted package. A rollback must not restore personal-computer production
acquisition or bypass Contract v1.

## Impacted contracts

- [RAW Package Contract v1](../contracts/raw-package-v1.md)
- `cardbi.connector.SourceExtractor`, `ExtractionRequest`, and `ExtractionResult`
- `cardbi.ingestion.verify_raw_package` and immutable manifest/package value objects
- allowlist-only extraction and RAW verification events
- the managed acquisition host and RAW-store ACL/ownership operational contract

## Acceptance evidence

- Tasks 1–5 provide synthetic offline tests for configuration, strict manifests, safe paths,
  completion, size, hashes, ordered schema, row counts including zero rows, immutable connector
  values, dependency direction, and redacted observability.
- Windows verification tests cover read-only sharing, native-handle cleanup, reparse rejection,
  and denial of mutation/replacement while verifier handles are retained. The POSIX-only mutation
  test is expected to skip on Windows.
- Round-0 acceptance runs the full pytest, Ruff format, Ruff lint, mypy, and repository secret-scan
  commands recorded in `task-6-report.md`.
- No real SmartBI request or MySQL connection is part of Round 0.
- Exit criterion 1 is satisfied by the project owner's acceptance on 2026-09-22.
