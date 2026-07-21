# ADR-006: Ingestion transactions and cross-resource recovery

- **Status:** Accepted
- **Date:** 2026-07-21
- **Implementation milestone:** MVP / PL-03

## Context

Artifact ingestion spans two durability domains: immutable bytes in the filesystem content-addressed
store and canonical metadata in SQLite. They cannot participate in one atomic commit. Evidence-event
ingestion is SQLite-only but writes an event, inline observations, artifact links, and entity links
that must become visible together. The SDK and CLI also need one deterministic result without adding
a runtime JSON Schema dependency.

The public artifact-v1 and evidence-event-v1 contracts already describe the accepted logical
records. PL-03 must not weaken those contracts, synthesize missing entities, treat claims as
observations, or claim cross-resource atomicity that the local adapters cannot provide.

## Decision

### Validation and canonical records

The standard-library runtime implements closed, typed decoders for artifact v1 and evidence-event
v1. It rejects missing and unknown keys, unsupported schema versions, malformed IDs and date-times,
duplicate JSON keys and set members, non-finite numbers, invalid temporal order, unsafe sizes, and
unknown cross-record references before a canonical event is written.

Input and reconstructed stored JSON are bounded to 1 MiB, nesting depth 32, and 100,000 JSON values
before object allocation proceeds. Stored event reconstruction also counts relationships first and
uses limit-plus-one reads before materializing at most 1,000 observations, 1,000 artifact
references, 1,000 entity references per observation, and 10,000 total references. Artifact content
retains the existing 64 MiB CAS limit, and observation bodies allow at most 256 Ki characters.
These are application safety limits; they do not narrow the artifact-v1 or evidence-event-v1 wire
schemas.

Only `identity` artifact storage is implemented in PL-03. A schema-valid `zstd` record receives an
explicit unsupported-encoding error before side effects. The declared digest and both identity
sizes must match the supplied original bytes.

Canonical records fill absent collection/object fields with empty values, use compact sorted-key
UTF-8 JSON for object persistence, and preserve caller array order. RFC 3339 timestamp strings are
preserved while comparisons use their aware instants; `recorded_at` may equal but may not precede
`observed_at`. No ordering rule is invented between artifact `created_at` and provenance
`ingested_at`, because artifact v1 does not define one.

### SDK and CLI results

`Ledger.ingest_artifact(document, content)` and `Ledger.ingest_event(document)` return an immutable
receipt containing the canonical record. Identical reuse returns that same record; a stable ID with
different canonical content raises a conflict.

The new additive `praxisledger.ingest_result/v1` JSON Schema is the CLI result contract. Success
contains the operation, `created`, `existing`, or `recovered` disposition, canonical record ID,
record fingerprint, and canonical artifact or event. Failure contains the operation plus a stable
error code and bounded message. JSON is the default and text is explicit.

CLI exit codes are:

- `0`: created, existing, or recovered success;
- `2`: command-line usage rejected by `argparse`;
- `3`: document, schema version, digest, encoding, time, input I/O, or size rejection;
- `4`: stable-ID conflict or missing canonical reference; and
- `5`: storage, integrity, migration, or recovery failure.

This is an additive public contract. Artifact v1 and evidence-event v1 are unchanged, so neither
requires a wire-version change. The result schema has its own valid and invalid boundary fixtures
and resolves its record branch to those existing public contracts.

### Artifact ordering and recovery

Artifact ingestion validates the complete record and bytes, rejects any already-visible metadata
conflict, then publishes or verifies the immutable CAS bytes before starting the SQLite metadata
transaction. SQLite uses its existing single-writer posture and `BEGIN IMMEDIATE` to insert or
compare the complete canonical record.

The forward-only recovery policy is:

- CAS and metadata both new returns `created`.
- CAS and metadata both already identical returns `existing`.
- Exactly one side newly repaired by an identical retry returns `recovered`.
- A crash or database failure after CAS publication may leave a valid unreferenced CAS blob. It is
  retained as evidence and never deleted automatically.
- Retrying the identical envelope and original bytes registers that orphaned blob.
- A metadata row whose externally removed CAS bytes are supplied again is repaired only when its
  metadata and bytes match exactly.
- Conflicting metadata and corrupt immutable bytes are never overwritten or repaired silently.

This order ensures an interrupted API call cannot create a visible SQLite artifact record before
its bytes were durable. It does not prevent an external actor from deleting bytes after commit;
reads and event references verify CAS integrity and report that condition.

### Event transaction and observation order

Event ingestion verifies referenced CAS bytes, then begins one `BEGIN IMMEDIATE` SQLite transaction.
Inside that transaction it rechecks artifact metadata and entity rows and inserts the event,
artifact links, observations, and entity links. Any conflict, missing reference, constraint error,
exception, or process interruption rolls back the whole event. `source_event_id` remains provenance,
not a second uniqueness key.

SQLite migration v3 adds `observations.ordinal` and a unique `(event_id, ordinal)` index. Existing v1
and v2 databases never stored multi-observation order, so one materialized window ranking backfills
their rows deterministically by observation ID without a correlated prefix scan per row. All PL-03
and later writes preserve explicit caller order. Artifact and observation-entity links already had
ordinals.

### Milestone truthfulness

Project status remains Bootstrap. The roadmap changes that payload only after fresh-store ingest,
deduplication, exact and phrase retrieval, projection, and recovery checks all exist; PL-03 supplies
only the ingestion portion.

## Consequences

- The SDK and CLI share one operation and canonical record implementation.
- Retries are deterministic and safe across both documented artifact crash windows.
- A CAS orphan is expected recovery evidence, not corruption and not a cleanup authorization.
- Event visibility is atomic within SQLite, including inline observation order and links.
- Runtime validation must remain differential-tested against public schemas because `jsonschema`
  stays a development-only dependency.
- External filesystem tampering between CAS verification and event commit remains outside the
  supported single-writer trust boundary and is detected on subsequent verified access.

## Alternatives rejected

- **Write SQLite metadata before CAS bytes:** permits a canonical record that immediately points to
  missing content after interruption.
- **Delete CAS bytes after a metadata failure:** can destroy evidence or race an identical writer;
  immutable orphans are safer and retryable.
- **Sort input arrays to avoid a migration:** silently changes observable JSON and loses source
  order even though related storage tables already preserve ordinals.
- **Create placeholder entities:** invents canonical records outside PL-03 and weakens reference
  integrity.
- **Add `jsonschema` to runtime dependencies:** violates the standard-library-only Bootstrap/MVP
  boundary for a small closed pair of accepted inputs.
- **Claim distributed or multi-writer atomicity:** exceeds the local single-writer SQLite/CAS
  architecture.
