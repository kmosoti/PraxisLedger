# ADR-003: SQLite, FTS5, and filesystem content addressing

- **Status:** Accepted
- **Date:** 2026-07-20
- **Implementation milestone:** MVP

## Context

PraxisLedger needs transactional local metadata, typed temporal relations, lexical retrieval, and
durable artifact bytes. It does not initially need a network database or distributed writer set.

## Decision

Use SQLite for canonical metadata, graph projections, chunks, and claims. Use FTS5 for the lexical
baseline. Use a filesystem content-addressed store keyed by the SHA-256 digest of original bytes
for raw artifacts.

Connections use WAL mode for reader/writer concurrency and retain a single-writer application
discipline. Extension loading stays disabled. Trusted schema is disabled, memory mapping defaults
to zero for security-sensitive stores, and migrations plus integrity checks are explicit.

Compressed bytes may be stored later, but digest identity always refers to the original content.

## Consequences

- One local application directory can be backed up and inspected.
- Readers can proceed during a writer transaction, but only one writer exists.
- Network filesystems and multi-host access are unsupported unless a later ADR changes the store.
- FTS5 provides a deterministic baseline before optional semantic retrieval.
- Database files crossing trust boundaries require defensive opening and validation.

## Alternatives rejected

- **Client/server database at Bootstrap:** operational cost without a current deployment need.
- **Artifacts as SQLite blobs:** makes large immutable content and deduplication less inspectable.
- **Vector index as primary retrieval:** skips the exact and lexical baselines needed for evaluation.
