# Capability roadmap

The roadmap is ordered by evidence and dependency, not calendar promises.

## Bootstrap

**Outcome:** the repository is implementable without overstating product behavior.

Exit criteria:

- charter, thesis, scope, architecture, threat model, and evaluation method are reviewable;
- ADR-001 through ADR-005 are accepted;
- seven public JSON Schema 2020-12 contracts have valid and invalid fixtures;
- package build, JSON-first status, and schema inspection work;
- CI enforces Python 3.14, formatting, linting, typing, tests, and coverage.

## MVP

**Outcome:** deterministic evidence ingest and retrieval work end to end.

Ordered slices:

1. SQLite bootstrap, migrations, defensive connection settings, and integrity checks.
2. SHA-256 content-addressed artifact storage and deduplication.
3. Event and artifact ingestion through SDK and CLI.
4. Exact lookup and FTS5 indexing/retrieval.
5. A deterministic Markdown projection and smoke corpus.

Exit requires fresh-store, migration, deduplication, exact lookup, phrase retrieval, projection,
and recovery tests. The bootstrap status payload changes only when these checks exist.

## Alpha

**Outcome:** temporal graph and explicit reasoning operators answer cited benchmark queries.

Implemented slices now include entities, edges, claims, validity and supersession folding, four
fixed rule-planned query classes, structured-claim answer compilation, contradiction and confidence
abstention, no-evidence handling, immutable replay capsules, and deterministic Markdown/OKF v0.1
answer projections.

The remaining Alpha exit gate is PL-07b: run the already reviewed gold corpus through the real
reasoning boundary, retain exact evaluation provenance, and enforce the agreed fact-recovery,
temporal-state, contradiction/supersession, capability-synthesis, unsupported-claim, and citation
checks. Until that gate passes, project status remains `mvp`.

## Beta

**Outcome:** policy choices have measured evidence and useful adjacent-system boundaries.

Compression dictionaries, confidence calibration, context compression, vectors, and integrations
enter only behind baselines and explicit adapters. Unsupported-claim and temporal-correctness gates
take priority over raw recall.

## Release candidate and v1

An optional daemon or HTTP/MCP transport is considered only when a shared-process use case exists.
Release evidence, SBOMs, migration guarantees, compatibility policy, and a stable SDK are required
before v1. Rust remains conditional on a benchmarked hot path.
