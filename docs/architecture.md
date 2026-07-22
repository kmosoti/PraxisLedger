# Architecture

## System boundary

PraxisLedger consists of four conceptual layers:

1. a canonical evidence ledger;
2. a temporal graph projection;
3. a retrieval and reasoning runtime; and
4. portable Markdown/OKF-compatible projections.

Only the first layer owns observations. The other layers are reproducible views or consumers.

```mermaid
flowchart LR
    n_ingress["Evidence ingress"] --> n_normalize["Normalize"]
    n_normalize --> n_events["Evidence events"]
    n_normalize --> n_cas["Artifact CAS"]
    n_events --> n_temporal["Temporal graph"]
    n_events --> n_search["Exact + FTS5"]
    n_cas --> n_search
    n_temporal --> n_planner["Explicit planner"]
    n_search --> n_planner
    n_planner --> n_answer["Cited answer or abstention"]
    n_answer --> n_output["Evaluation + projection"]
```

## Authority and replay

- A raw artifact is identified by the SHA-256 digest of its uncompressed bytes.
- An evidence event records source, observation time, recording time, and inline observations.
- An observation is immutable and scoped to its event in contract v1.
- Entities provide stable graph anchors.
- Edges and claims carry validity windows, confidence, status, and evidence references.
- Claims may be superseded or retracted without mutating supporting events.
- Answers are derived envelopes. They are never silently written back as observations.

Given the same canonical events, accepted schema versions, and projection code, graph state and
answers are replayable. PL-06 records the request, fixed plan and policy, retrieval and traversal
outputs, selected evidence, structured claims, conflict and lifecycle state, identity context,
answer, replay-derived v2 outcome/lifecycle basis, and fingerprints in an immutable SQLite
execution capsule. Replay revalidates the capsule,
including nested retrieval/traversal contracts, identities, and self-fingerprints, and reruns pure
answer compilation without requiring an older graph or lexical index. Model execution is disabled
and recorded as `null`.

PL-07b evaluates those boundaries without creating another source of truth. A separately versioned,
gold-blind runtime profile translates frozen public snapshots into isolated temporary ledgers using
ordinary ingest, index, graph, retrieval, traversal, and reason operations. Each treatment report
retains its runtime identities; an ordered suite binds the reports, exact source, semantic and
physical corpus digests, profile, commands, and environment. Gate policy and result contracts sit
outside the ledger and never write evaluation judgments back as observations.

The post-run v2 assessor requires the adapter output to equal its replay-authenticated reasoning
projection before checking structured claim support, citations, temporal state, conflicts, and
lifecycle resolution. Gold answer prose remains a diagnostic input to exact-match metrics, not an
executable template.

## Intended runtime boundaries

The embedded library owns domain models and application operations. Ports isolate the ledger,
artifact store, search index, digest implementation, graph projector, and document projector.
SQLite, the filesystem CAS, FTS5, and Markdown are the implemented adapters. The current reasoner
is a standard-library rule planner over typed retrieval and graph results, not a model adapter.

An optional local daemon may later wrap the same application operations for a single-writer,
many-reader process. HTTP or MCP endpoints cannot define semantics that the SDK does not expose.

## Storage posture

The MVP uses SQLite in WAL mode for local concurrency while retaining a single-writer discipline.
FTS5 supplies lexical retrieval. Extension loading stays disabled. Raw artifact bytes live outside
SQLite in a digest-addressed tree; normalized metadata and chunks live in SQLite. Reasoning
capsules are bounded derived rows: they do not alter canonical evidence or `ledger_revision`.

Compression is a storage encoding, not identity. Digests are computed over original bytes, and raw
content remains recoverable. Dictionary policies require measured fixture corpora.

## Retrieval order

1. exact identifiers and typed filters;
2. FTS5 term and phrase retrieval;
3. graph expansion from selected anchors;
4. time-window filtering;
5. supersession and contradiction folding;
6. optional, explicitly enabled vector fallback.

The planner maps each supported query class to one versioned operator chain. Callers supply typed
retrieval operands separately from query prose and cannot inject, remove, or reorder operators.
Only active structured graph claims can compile an answer; unresolved conflict, insufficient
support, or low confidence yields explicit abstention.

## Current implementation boundary

The package implements contract inspection, the SQLite evidence ledger, filesystem CAS, ingestion,
exact and lexical retrieval, evidence Markdown, temporal graph projection and traversal, fixed
rule-planned reasoning, immutable replay, and Markdown/OKF v0.1 concept answer projections. The
package also implements the PL-07b gold-blind runtime adapter, ordered seven-treatment suite,
authenticated report verification, and fail-closed policy engine. The exact source-bound v2 suite
passes the approved Alpha policy, and CI authenticates the retained reports and recomputes the
retained gate decision. Project status is `alpha`. Vector fallback, calibration, compression,
daemon transports, integrations, model execution, package release, and production fitness remain
future boundaries.
