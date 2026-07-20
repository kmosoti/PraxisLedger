# ADR-004: Vector retrieval is optional and evidence-gated

- **Status:** Accepted
- **Date:** 2026-07-20
- **Implementation milestone:** Beta or later

## Context

Semantic similarity can improve recall, but it introduces model, index, migration, reproducibility,
and dependency choices. PraxisLedger already has strong exact, lexical, typed graph, and temporal
signals.

## Decision

Do not include a vector runtime dependency or vector field in the required v1 query modes. Establish
gold-corpus baselines for exact, FTS5, graph, and temporal retrieval first.

A future vector adapter must be opt-in, sit behind a stable embedding/search port, record model and
index versions, preserve deterministic non-vector operation, and demonstrate an evaluation gain
without an unacceptable unsupported-claim or latency regression.

## Consequences

- Bootstrap and MVP remain dependency-light and reproducible.
- Vector experiments can be replaced without changing the ledger.
- Hybrid retrieval is possible later but cannot become an invisible default.
- Failure or absence of the adapter must leave exact and lexical retrieval usable.

## Alternatives rejected

- **Required embeddings from day one:** adds cost and version drift before a baseline exists.
- **Never use vectors:** precludes a potentially useful recall adapter without evidence.
