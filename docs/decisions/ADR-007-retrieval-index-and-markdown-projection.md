# ADR-007: Bounded FTS5 retrieval and revision-bound Markdown projection

- **Status:** Accepted
- **Date:** 2026-07-21
- **Implementation milestone:** MVP / PL-04

## Context

PL-04 completes the MVP with exact lookup, lexical retrieval, and a portable evidence projection.
The boundary must preserve immutable evidence authority, reject caller-authored SQL and FTS syntax,
remain reproducible after deleting derived state, and expose enough provenance to evaluate every
hit. The existing `praxisledger.query/v1` envelope describes later retrieval-plus-reasoning intent;
its free-form question text is not an executable lexical grammar and must not be reinterpreted as
one.

SQLite databases and artifact bytes may also cross trust boundaries. FTS input, result count,
source reconstruction, and projection output therefore need explicit limits and fail-closed
revision checks rather than best-effort partial results.

## Decision

### Additive public contracts

Add four independent JSON Schema 2020-12 contracts:

- `praxisledger.retrieval_request/v1` is a bounded exact and literal lexical request;
- `praxisledger.retrieval_result/v1` is a success/failure result with stable source references,
  citations, stage provenance, named signals, deterministic rank, and a result fingerprint;
- `praxisledger.index_result/v1` reports the source revision, entry count, and deterministic index
  fingerprint of a complete rebuild; and
- `praxisledger.projection_result/v1` reports the named revision, exact output path, byte count,
  content digest, and projection fingerprint of Markdown publication.

These contracts are additive. No previously valid artifact, event, ingest result, query, entity,
edge, claim, answer, or evaluation-report document changes meaning or validity. Each new contract
has a valid fixture, one focused invalid boundary fixture, schema self-validation, format checking,
and semantic success/failure tests.

An exact selector names one artifact, event, observation, entity, edge, or claim. Observation
identity is always the pair `(event_id, observation_id)` because observation IDs are unique only
inside an event. Requests may combine exact and lexical stages. Exact selectors are deduplicated
and sorted by stable source reference before execution.

Lexical input contains only literal terms and phrases plus an explicit `all` or `any` operator.
Terms contain no whitespace. Both forms are Unicode-normalized, reject control-only and
punctuation-only atoms, and are always double-quoted by the internal compiler. Embedded quotes are
doubled. Callers cannot supply field selectors, operators, proximity expressions, wildcards, SQL,
or an FTS expression. Typed filters are closed arrays of event types, observation kinds, and media
types.

The runtime additionally enforces limits that JSON Schema cannot express completely: at most 32
exact selectors, 32 total lexical atoms, 32 terms, 16 phrases, 256 characters per atom, 4 KiB of
compiled FTS, 16 values per filter, and 100 returned hits.

### Ledger revision

`praxisledger.ledger-revision/v1` is a SHA-256 fingerprint over a fixed table sequence and the
canonical ordered rows for artifacts, evidence events, observations, entity anchors, artifact
links, observation-entity links, and entity aliases. Table and row boundaries are included in the
hashed byte stream. Before any row is decoded or retained, SQL limit-plus-one and byte-length
probes cap that complete table sequence at 10,000 rows and 16 MiB of stored values; incremental
hashing separately stops if canonical serialization exceeds 16 MiB. Nested observations and
relationship rows count toward the same ledger-wide budget. This is a current-state identity, not
a historical snapshot API.

The fingerprint excludes every rebuildable or presentation-specific table: legacy chunks, graph
edges and claims, supersession/evidence projection rows, projection metadata, lexical mappings,
FTS internals, and index state. Exact edge and claim reads expose their own result fingerprint;
PL-05 owns the revisioned temporal-graph snapshot contract. A storage migration that adds only a
derived structure therefore does not change the logical evidence revision.

A caller-supplied revision must equal the current revision. Index replacement rechecks the source
revision inside `BEGIN IMMEDIATE`, and lexical retrieval requires index state to name the same
revision as the read transaction. Missing, stale, or concurrently invalidated state fails; it never
returns an incomplete lexical result.

### Derived contentless FTS5 index

SQLite migration v4 adds:

- `lexical_sources`, a stable row-ID-to-source mapping containing identities, chunk ordinals,
  content digests, and typed filter metadata but no source body;
- contentless `lexical_fts`, which stores tokenizer state rather than authoritative text; and
- singleton `lexical_index_state`, which records the covered ledger revision, entry count, and
  logical index fingerprint plus an internal FTS-state integrity seal.

Extension loading remains disabled. A supported Python 3.14 SQLite build must provide built-in
FTS5; missing FTS5 is an explicit migration failure, never a dynamic-extension fallback.
Connections cap individual SQLite values at 32 MiB, SQL text at 1 MiB, columns at 100, expression
depth at 100, compound terms at 50, bound variables at 1,000, attached databases at zero, and
SQLite worker threads at zero before schema or data is read.

Rebuild captures a bounded canonical snapshot, reads verified CAS bytes, and prepares all entries
outside the write transaction. Text is normalized to NFC with LF line endings and divided into
fixed 2,048-character windows. Observation bodies are always eligible. Artifact bytes are eligible
only when identity-encoded, strictly UTF-8, and explicitly allowlisted as text: plain text,
Markdown, CSV, HTML, JSON/JSON-LD, or XML. Binary and unknown media types are skipped rather than
guessed. Invalid UTF-8 in a declared textual artifact is an explicit storage failure.

At most 10,000 entries and 16 MiB of normalized UTF-8 text may enter one MVP index. Source
references and content digests are validated again at the SQLite adapter. A separate bounded,
in-memory FTS5 build using the identical tokenizer produces an expected seal over ordered shadow
state after commit. Seal preparation finishes before the write transaction; replacement deletes
and reinserts mapping and FTS rows, runs FTS5's internal integrity check, stores state, and makes
`COMMIT` the final rebuild operation. Any reported rebuild failure therefore leaves the last valid
index available. Retrieval preflights mapping count and aggregate bytes, reconstructs the logical
mapping fingerprint, and compares the current contentless FTS shadow state with the seal before
executing `MATCH`. Same-count term replacement therefore fails closed instead of silently creating
false matches or omissions. The public index fingerprint remains portable: it covers the source
revision plus ordered source references, content digests, and filter metadata, not SQLite
implementation bytes.

### Retrieval, ordering, and source checking

`Ledger.retrieve()` parses the closed request, compiles lexical literals, and asks SQLite to read
the ledger revision, exact records, and FTS mappings in one transaction. Exact runs before lexical.
Exact hits carry `exact_match = 1.0`; lexical hits carry SQLite's raw `fts5_bm25` under that explicit
name. No score is presented as a calibrated probability.

Exact ties sort by source reference. Lexical ties sort by ascending BM25, source kind, event/source
identity, numeric chunk ordinal, and then the full source reference. Thus chunk 2 precedes chunk 10
for equal scores. The combined list preserves stage order, applies the request limit, and assigns
one-based ranks. Typed filters are applied to matching metadata; a filter on a field a source does
not possess excludes that source. Missing exact IDs produce no hit rather than a synthesized
placeholder.

FTS execution uses bound parameters and a progress handler capped at one million approximate
SQLite virtual-machine instructions. Search returns only source mapping rows. The SDK reconstructs
each selected chunk from its canonical observation or verified CAS bytes and compares the derived
content digest with the mapping before returning text. A corrupt mapping therefore fails closed;
rebuild repairs derived state without changing evidence.

### Markdown projection and CLI

`Ledger.project_markdown(revision, output)` renders the bounded canonical artifact/event snapshot,
not search-index rows. Output uses UTF-8, LF endings, a fixed identity order, a heading that names
the ledger revision, and stable artifact/event/observation citations. Evidence bodies are indented
code so headings, HTML, and other Markdown supplied by evidence remain quoted data. A checked
byte buffer enforces a 32 MiB output ceiling while appending one line at a time; rendering stops
before publication instead of first allocating an unbounded line list, joined string, and encoded
copy.

Publication writes a mode-`0600` temporary file in a non-symlink parent, flushes it, and links it to
a new target. Existing or symlinked targets are never overwritten. The receipt digest is computed
over the exact published bytes. Markdown remains a projection and is not written back as evidence.

The CLI is JSON-first and exposes:

```text
praxisledger index rebuild --application-directory DIR
praxisledger retrieve --application-directory DIR --request REQUEST.json
praxisledger project markdown --application-directory DIR --ledger-revision REV --output PATH
```

Explicit text output is available with `--format text`. Exit `0` is success, `2` remains argparse
usage, `3` is invalid or resource-bounded input, `4` is a stale/mismatched revision or existing
output, and `5` is storage/integrity failure.

### Milestone truthfulness

The status payload changes to MVP only with fresh-store ingest, migration, recovery, exact lookup,
term/phrase retrieval, deterministic rebuild, projection, CLI, and full repository gate coverage.
It lists graph traversal, reasoning, OKF-compatible projection, vectors, daemon transports, and
integrations as planned.

## Consequences

- Exact and lexical retrieval are independently testable and carry stable provenance.
- Deleting all lexical derived rows loses no evidence; a deterministic rebuild recreates them.
- A stale index creates an explicit operational step instead of silently omitting new evidence.
- Contentless FTS avoids storing a second authoritative source body, at the cost of reconstructing
  at most the selected 100 chunks after ranking and validating an implementation-owned FTS seal
  before each lexical read.
- Current-state revision checks detect concurrent ingest but do not provide historical reads.
- Raw BM25 ordering is deterministic for one index but is not a cross-corpus confidence measure.
- Exact graph-table lookup is available for stable IDs, while temporal graph lifecycle and
  snapshot semantics remain PL-05 work.

## Alternatives rejected

- **Execute `query_text` from `query/v1`:** conflates human intent with an executable grammar and
  creates an injection boundary the contract does not define.
- **Accept raw FTS5 strings:** permits operators, column selection, expansion, and unbounded work.
- **Store normalized source bodies in the mapping table:** duplicates evidence authority and makes
  drift harder to detect.
- **Update the index incrementally during ingest:** couples canonical commit availability to a
  rebuildable projection and complicates CAS/SQLite recovery.
- **Auto-rebuild on retrieval:** turns a read into an unannounced write and hides stale-state
  evidence from operators.
- **Overwrite projection paths:** risks destroying user files and makes rerun behavior ambiguous.
- **Add a vector fallback at MVP:** skips the required exact and lexical baseline and lacks accepted
  evaluation evidence.
