# Threat model

## Protected assets

- immutable artifact bytes and their digest identity;
- event, observation, entity, edge, claim, query, and answer integrity;
- provenance, time, supersession, and citation relationships;
- local filesystem and process authority;
- replay and evaluation evidence; and
- operator trust in abstention and unsupported-claim controls.

## Trust boundaries

Evidence payloads, imported files, logs, database files, projections, model output, and adapter
input are untrusted. The local application configuration and code are trusted only to the extent
that their exact versions and integrity are known. A database touched by another trust domain is
not automatically trusted because it uses SQLite.

## Threats and required controls

| Threat | Required control |
|---|---|
| Path traversal or CAS overwrite | Derive storage paths only from validated lowercase SHA-256 digests; create immutably; verify bytes on read. |
| Digest confusion after compression | Hash original bytes; record encoding and both sizes separately; verify after decompression. |
| SQL or FTS injection | Parameterize values; never accept caller-authored SQL; bound FTS syntax through a query compiler. |
| Malicious SQLite schema or file | Keep extension loading disabled, set trusted schema off, use defensive mode when exposed by the adapter, keep mmap off for suspect files, lower limits, and run integrity checks. |
| Resource exhaustion | Bound payload size, decompression ratio, query limit, graph depth, FTS work, and execution time. |
| Evidence prompt injection | Treat evidence as quoted data; rule planners ignore embedded instructions; isolate model context from authority. |
| Unsupported synthesis | Require citations, minimum support policy, contradiction checks, and explicit abstention. |
| Caller-authored plan or prose execution | Keep query prose non-executable; accept only typed retrieval operands and built-in query-class plans. |
| Reason-capsule corruption | Bound and authenticate canonical JSON plus nested operator results; reject duplicate keys; compare stored identities and metadata; replay deterministic answer compilation. |
| Temporal corruption | Use explicit UTC timestamps, ordered validity intervals, append-only events, and tested supersession rules. |
| Projection drift | Generate projections from a named ledger revision and verify reproducibility. |
| Sensitive-data leakage | Preserve source classification, minimize projections, and require explicit export policy before integrations. |
| Dependency or build compromise | Keep runtime dependencies minimal, lock development tools, pin CI actions, and add release provenance before publication. |

## Current local runtime posture

The local runtime opens SQLite databases, ingests evidence, reads local files, indexes literal text,
projects temporal graph state, and writes explicitly requested projections. It does not fetch a
network, load SQLite extensions, execute evidence content, invoke a model, or expose a daemon.
Schema names, query classes, retrieval modes, graph operations, reason operators, and projection
kinds are closed choices rather than executable caller strings.

Reasoning treats observation bodies as inert quoted content. Query prose is stored as intent but
never becomes SQL, FTS syntax, or a plan. Answers can use only explicit active structured graph
claims seeded by selected observations. An active conflict expands selection to both endpoints, so
retrieval cannot hide the other side. Active conflicts, insufficient structured support, and low
confidence fail to abstention rather than choosing a winner or inventing text. Execution capsules
are derived state and do not grant authority to write canonical observations.

## Maintained local-runtime gates

Tests cover path traversal, digest mismatch, duplicate content, symlink handling, oversized payload
rejection, transaction rollback, malicious FTS input, extension-loading posture, integrity
failures, interrupted-write recovery, stale graph/index rejection, contradiction abstention,
reason-capsule and nested-result corruption, bounded replay, and non-overwriting answer projection.

## Residual risks

SQLite's Python API does not expose every native defensive control uniformly; the adapter must
document which guarantees are enforced by API, connection pragmas, process policy, and input
ownership. Confidence policy cannot remove false inference risk, so abstention and evaluation
remain required controls.
