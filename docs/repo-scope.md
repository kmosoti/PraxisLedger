# Repository scope

## In scope

- Versioned evidence, entity, temporal edge, claim, query, and answer contracts.
- An embedded Python SDK and deterministic local CLI.
- SQLite as the future canonical metadata and graph store.
- Filesystem content-addressed storage for immutable raw artifacts.
- Exact lookup, FTS5 retrieval, typed graph expansion, time filtering, and contradiction handling.
- Explicit planning and reasoning operators.
- Evaluation fixtures, calibration evidence, and reviewable Markdown/OKF-compatible projections.
- Thin, optional adapters for adjacent systems when their boundary contracts are known.

## Out of scope

- A generic agent framework or autonomous task runner.
- A hosted knowledge platform, mandatory cloud control plane, or distributed database.
- A daemon as the domain authority.
- Unreviewable LLM-authored query plans in the first reasoning runtime.
- Vector retrieval enabled by default before baseline evidence justifies it.
- Rust introduced because the project might someday need speed.
- Treating generated projections, summaries, embeddings, or claims as canonical raw evidence.
- Executing SQL, loading SQLite extensions, or trusting databases supplied by another trust domain
  without explicit hardening.

## Current Bootstrap boundary

Bootstrap owns documentation, accepted architectural decisions, JSON schemas and fixtures, an
installable package, truthful inspection commands, and CI. It does not own partial implementations
of the MVP. Future directories should be created with working behavior, not as empty promises.

## Owner decisions intentionally open

- repository license;
- package publication target and release owner;
- the first production evidence corpus;
- whether any local daemon is actually needed;
- thresholds for evaluation gates after baseline measurements exist.
