# Project charter

## Mission

PraxisLedger makes work evidence durable, queryable, and reviewable without collapsing raw
observations into opaque summaries. It will ingest evidence, maintain a temporal graph of derived
entities and claims, retrieve support with deterministic operators, and compile cited answers or
explicit abstentions.

## Users

The first users are local engineering tools and operators that need to answer questions such as:

- What happened, and which artifact records it?
- What was true at a particular time?
- Which later observation superseded or contradicted an earlier claim?
- What evidence supports a claimed capability?

Human readers consume Markdown/OKF-compatible projections. Embedded tools use the Python SDK and
CLI. A shared process is optional and cannot become the domain's authority.

## Principles

1. Evidence before assertion.
2. Observations are immutable; claims are derived and revisable.
3. Every derived answer preserves provenance and time semantics.
4. Precision and unsupported-claim rate matter more than fluent coverage.
5. Replayable rules precede hidden model planning.
6. Local operation cannot require a cloud backend.
7. Portable documents are projections, not the canonical ledger.

## Success criteria

Bootstrap succeeds when the package installs, public schemas validate positive and negative
fixtures, the CLI truthfully exposes only bootstrap capabilities, decisions are reviewable, and CI
enforces Python 3.14, build, format, lint, typing, tests, and coverage.

The MVP succeeds only when a fresh local store can ingest an artifact and event, deduplicate raw
content, retrieve it by exact and FTS5 queries, and emit a cited Markdown projection under
black-box tests.

Later reasoning work succeeds only when the gold corpus measures evidence precision and recall,
temporal correctness, contradiction resolution, abstention correctness, unsupported-claim rate,
latency, and confidence calibration.

## Non-claims

PraxisLedger does not currently claim:

- that the Bootstrap package ingests, stores, retrieves, reasons, or projects evidence;
- that graph retrieval is categorically better than other retrieval methods;
- that generated claims are true merely because they are stored;
- production-scale multi-writer or distributed operation;
- calibrated confidence before a labeled corpus and reliability evidence exist; or
- a performance benefit from vectors, compression dictionaries, Rust, or a daemon.

These boundaries are product requirements, not disclaimers to remove after the first demo.
