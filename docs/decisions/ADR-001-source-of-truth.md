# ADR-001: Canonical evidence and derived projections

- **Status:** Accepted
- **Date:** 2026-07-20

## Context

Logs, documents, execution artifacts, graph edges, claims, summaries, and portable knowledge files
have different authority. Treating all of them as interchangeable “memory” makes provenance,
temporal queries, correction, and replay ambiguous.

## Decision

The canonical system of record consists of immutable artifact identities and evidence events.
Observations are immutable records within an evidence event in contract v1.

Entities are stable anchors. Graph edges, claims, answers, and Markdown/OKF-compatible files are
derived projections. Claims carry validity, status, confidence, and evidence references. A later
observation may supersede or contradict a claim but may not rewrite its supporting event.

The MVP will persist canonical metadata and projections in SQLite and raw bytes in a filesystem
content-addressed store. The public schemas define the logical contract independently of storage.

## Consequences

- Replay can rebuild graph and answer state from evidence.
- Corrections append evidence and revise projections instead of mutating history.
- Exported documents remain portable but cannot silently become authoritative.
- Storage migrations must preserve event and artifact identity.
- The system must distinguish content encoding from content digest.

## Alternatives rejected

- **Markdown as the internal source of truth:** useful for projection, weak for transactional,
  temporal, and evidence-link integrity.
- **Claims as observations:** destroys the boundary between what happened and what was inferred.
- **One opaque vector store:** cannot supply the required provenance or replay guarantees.
