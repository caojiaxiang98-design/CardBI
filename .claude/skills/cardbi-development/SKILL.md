---
name: cardbi-development
description: Use when planning, implementing, reviewing, debugging, or changing CardBI code, schemas, SmartBI CLI ingestion, metrics, APIs, dashboards, HTML/PDF reports, exports, security, deployment, or architecture.
---

# CardBI Development

## Core principle

CardBI must remain a trustworthy batch analytics product: every displayed value comes from a versioned data contract and is reproducible from an auditable batch. The MPGS HTML is a presentation and analysis target, never a source of business data.

## Before changing CardBI

1. Inspect the repository, current plan, tests, migrations, and affected contracts.
2. State the affected layers and invariants before editing.
3. Read the references that match the change:
   - Product scope, pages, or report work: [product-and-report-contract.md](references/product-and-report-contract.md)
   - Python, API, SQL, templates, modules, or dependencies: [architecture-and-code-standards.md](references/architecture-and-code-standards.md)
   - Ingestion, schemas, metrics, deduplication, currency, cards, chargebacks, or fraud: [data-governance.md](references/data-governance.md)
   - Secrets, permissions, exports, tests, deployment, logging, or operations: [security-testing-operations.md](references/security-testing-operations.md)
4. For cross-cutting changes, read all four.
5. Use TDD for production behavior and run the relevant quality gates before claiming completion.

## Non-negotiable invariants

- SmartBI CLI is the current read-only batch source. CardBI is not a real-time decision platform. Do not introduce Kafka, CDC, Kubernetes, microservices, ClickHouse, or online models without an approved architecture change.
- The approved database baseline is MySQL 8.4 + InnoDB + `utf8mb4`: independent production MySQL, with CardBI application components deployed through Docker Compose. Inject the DSN; never assume database co-location, a container, or a fixed hostname. PostgreSQL-specific implementations and `REPLACE INTO` are prohibited; SQL, types, and migrations follow the architecture reference.
- Preserve RAW evidence; commit only validated, deduplicated ODS input versions. Build and validate DWD/DWS/ADS from fixed inputs before publishing an immutable report snapshot through a short pointer-switch transaction. Any failure retains the previous published report snapshot; see data governance for the two-stage contract. Raw CLI row count is a quality metric, not transaction volume.
- Use one versioned metric implementation and the same report snapshot for API, dashboards, HTML, PDF, and CSV. Preserve the sample HTML's eight chapters. Templates and chart code only render typed view models; they do not query or calculate business metrics.
- Never use MPGS sample numbers, mock values, or zero to disguise missing production data. Render `available`, `degraded`, `unavailable`, and genuine zero as distinct states.
- Keep currencies separate until an approved dated FX source exists. Treat identifiers as strings and money as fixed-precision decimals.
- Current masked PAN is a card-group observation key, not a guaranteed physical-card identity.
- No secrets, full PAN, sensitive commands, unrestricted exports, or unredacted logs. Internal deployment does not relax security requirements.
- Scope down under deadline pressure; do not trade away data truth, idempotency, tests, or minimum authorization.

## Required change contract

Every implementation or review must identify:

- user-visible outcome and affected HTML chapters/pages;
- source fields, batch coverage, metric definitions, and unavailable states;
- module/API/schema changes and compatibility impact;
- security and privacy impact;
- tests, reconciliation evidence, and rollback/migration path.

If evidence is missing, stop the affected feature at a degraded or unavailable state instead of inventing data.

## Quick example

Request: “Add issuer Top10.” Correct response: verify an issuer field or approved versioned BIN mapping, expose match/unknown rates, compute the metric once in the semantic layer, and reuse its view model everywhere. Without the mapping, keep the chapter unavailable; do not rename BIN6 ranking as issuer ranking.

## Red flags

- “It is only a demo, so sample numbers are fine.”
- “SmartBI returned this many rows, so that is the transaction count.”
- “Put it in one file now and refactor later.”
- “The frontend/PDF can recompute the same metric.”
- “It is internal, so auth, audit, retention, and redaction can wait.”
- “Use 1:1 FX temporarily.”
- “The masked card value uniquely identifies a card.”

Any red flag means stop, narrow the deliverable, and restore the relevant contract before continuing.
