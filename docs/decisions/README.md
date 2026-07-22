# Architecture decision records

Accepted records constrain implementation even when their runtime work belongs to a later
milestone.

| ADR | Status | Decision |
|---|---|---|
| [ADR-001](ADR-001-source-of-truth.md) | Accepted | Canonical evidence ledger and derived projections |
| [ADR-002](ADR-002-sdk-first.md) | Accepted | Embedded SDK and CLI before a daemon |
| [ADR-003](ADR-003-sqlite-fts5.md) | Accepted | SQLite, FTS5, and a filesystem CAS for the MVP |
| [ADR-004](ADR-004-vector-policy.md) | Accepted | Vector retrieval is optional and evidence-gated |
| [ADR-005 evaluation](ADR-005-evaluation-report.md) | Accepted | Frozen-corpus evaluation reports are public evidence contracts |
| [ADR-005](ADR-005-rust-interop.md) | Accepted | Rust requires a measured hot path and a stable port |
| [ADR-006](ADR-006-ingestion-recovery.md) | Accepted | CAS-first ingestion and transactional event recovery |
| [ADR-007](ADR-007-retrieval-index-and-markdown-projection.md) | Accepted | Bounded FTS5 retrieval and revision-bound Markdown projection |
| [ADR-008](ADR-008-temporal-graph-projection-and-traversal.md) | Accepted | Explicit temporal graph projection and bounded traversal |
| [ADR-009](ADR-009-rule-planned-reasoning-and-portable-answer-projections.md) | Accepted | Fixed rule-planned reasoning and portable answer projections |
| [ADR-010](ADR-010-runtime-evaluation-adapters-and-release-gates.md) | Accepted | Gold-blind runtime treatments and authenticated release gates |
| [ADR-011](ADR-011-versioned-alpha-reasoning-and-structural-assessment.md) | Accepted | Additive v2 reasoning, structural assessment, and schema-bound Alpha gates |
| [ADR-012](ADR-012-bounded-hostile-sqlite-preflight-and-integrity.md) | Accepted | Read-only hostile SQLite preflight and bounded typed integrity checks |

New decisions use the next number. Do not rewrite an accepted record to hide a reversal; add a
superseding ADR and link both directions.
