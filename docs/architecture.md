# Architecture

## System boundary

PraxisLedger consists of four conceptual layers:

1. a canonical evidence ledger;
2. a temporal graph projection;
3. a retrieval and reasoning runtime; and
4. portable Markdown/OKF-compatible projections.

Only the first layer owns observations. The other layers are reproducible views or consumers.

```text
ingress -> normalize -----> evidence events -----> temporal graph
             |                    |                      |
             +--> raw artifact CAS                       |
                                  +--> exact / FTS5 <-----+
                                             |
                                      explicit planner
                                             |
                                      cited answer
                                             |
                                  evaluation + projection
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
answers must be replayable. Any nondeterministic model synthesis must record the exact selected
evidence and execution context before it can be evaluated.

## Intended runtime boundaries

The embedded library will own domain models and application operations. Ports will isolate the
ledger, artifact store, search index, clock, digest implementation, graph projector, reasoner, and
document projector. SQLite, the filesystem CAS, and Markdown will be default adapters.

An optional local daemon may later wrap the same application operations for a single-writer,
many-reader process. HTTP or MCP endpoints cannot define semantics that the SDK does not expose.

## Storage posture

The MVP will use SQLite in WAL mode for local concurrency while retaining a single-writer
discipline. FTS5 supplies lexical retrieval. Extension loading stays disabled. Raw artifact bytes
live outside SQLite in a digest-addressed tree; normalized metadata and chunks live in SQLite.

Compression is a storage encoding, not identity. Digests are computed over original bytes, and raw
content remains recoverable. Dictionary policies require measured fixture corpora.

## Retrieval order

1. exact identifiers and typed filters;
2. FTS5 term and phrase retrieval;
3. graph expansion from selected anchors;
4. time-window filtering;
5. supersession and contradiction folding;
6. optional, explicitly enabled vector fallback.

The planner initially maps supported query classes to explicit operators. It does not let a model
invent arbitrary joins or SQL.

## Bootstrap implementation

The current package implements only project status and bundled-contract inspection. The schemas
make future boundaries reviewable without introducing fake storage, service, adapter, or reasoning
modules.
