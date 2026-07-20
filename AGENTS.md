# PraxisLedger Agent Guide

## Repository identity

PraxisLedger is a local-first evidence ledger with a temporal graph projection and a
precision-first retrieval/reasoning boundary. It is not a generic agent framework, hosted
knowledge platform, or distributed service.

The current milestone is **Bootstrap**. Do not describe SQLite persistence, content-addressed
storage, ingestion, retrieval, reasoning, projections, daemon transports, integrations, vectors,
or Rust accelerators as implemented until their milestone-owned code and tests exist.

## Invariants

- Immutable observations precede derived claims.
- Claims are temporal, confidence-bearing, revisable, and linked to evidence.
- The embedded Python SDK and deterministic CLI are authoritative.
- Markdown and OKF-compatible output are projections, not the source of truth.
- Retrieval is precision-first: exact, lexical, graph, temporal and contradiction checks, then an
  explicitly enabled vector fallback if one is ever accepted.
- Runtime planning begins as explicit rules and operators, not hidden model-authored plans.
- Raw evidence is never destroyed by context compression or projection.

## Source boundaries

- `schemas/` owns public JSON Schema 2020-12 contracts. A contract change requires a versioning
  decision, one valid fixture, one invalid boundary fixture, and contract tests.
- `src/praxisledger/` owns installable package behavior. Keep the bootstrap runtime
  standard-library-only.
- `fixtures/contracts/` contains reviewable examples, not generated test state.
- `docs/decisions/` records architecture choices before implementation cements them.
- `temp/deep-research-report.md`, when present, is design input supplied outside the tracked
  product. Do not edit or treat its citation markers as repository documentation.

Do not add empty future-facing directories. Add service, storage, adapter, Rust, projection,
experiment, or release paths only with working milestone-owned behavior.

## Engineering workflow

Inspect the active branch, status, affected contracts, relevant docs, and tests before editing.
Prefer typed boundaries, deterministic ordering, explicit errors, direct argv, and standard
library mechanisms. Do not add a runtime dependency without an ADR-level boundary benefit.

Keep behavior changes separate from broad refactors. Preserve unrelated and untracked user files.
Do not select a license, publish a package, create remote metadata, or mutate releases without
explicit authorization.

## Visual communication

Use a diagram only when it makes direction, sequence, state, hierarchy, or data relationships
materially clearer than concise prose or a table. Repository diagrams use Mermaid and must choose
the matching form: flowcharts for direction and dependencies, sequence diagrams for event order,
state diagrams for lifecycles, and entity-relationship diagrams for data relationships. These forms
are examples, not an allowlist; use another supported Mermaid form when it communicates the concept
better.

Keep each diagram focused on one concept and preferably no more than ten nodes. Split a larger view
instead of shrinking detail into an unreadable graph. Do not add decorative diagrams, duplicate
adjacent prose, or replace commands, output samples, and code with Mermaid. Avoid ASCII concept
diagrams unless plain-text rendering is itself the requirement.

Treat Mermaid identifiers as parser syntax: use neutral prefixed IDs such as `n_ledger`, put display
copy in quoted labels, and never reuse grammar words such as `graph` as bare IDs. Validate every
changed Mermaid block with the target renderer's Mermaid version; a fence or visual inspection is
not render evidence. For GitHub, use an `info` block to check its deployed version when syntax is
version-sensitive.

## Verification

Run focused checks first:

```text
uv build
uv run praxisledger status
uv run pytest tests/unit tests/contract -q
uv run ruff format --check .
uv run ruff check .
uv run ty check
```

The full repository gate is:

```text
uv run pytest --cov=praxisledger --cov-report=term-missing -q
```

CI must run on Python 3.14 with the lock file frozen. Do not weaken schema negative tests or the
coverage threshold to make a change pass.
