# Canonical model

Contract v1 separates immutable evidence from revisable graph state.

## Artifact

An artifact names immutable bytes by `sha256:<lowercase-hex>`. The digest is computed over original,
uncompressed bytes. Media type, sizes, storage encoding, creation time, and provenance are metadata;
they do not change identity.

## Evidence event and observation

An evidence event is the append boundary for one source occurrence or imported batch. It records:

- a stable event ID and event type;
- when the source says the event happened (`observed_at`);
- when PraxisLedger accepted it (`recorded_at`);
- source system and producer identity;
- zero or more artifact digests; and
- one or more immutable inline observations.

An observation has an ID unique within its event, a typed kind, a textual body, optional entity
references, and structured attributes. Observation is intentionally inline in v1: it has no
independent ingestion or deletion lifecycle. An evidence reference is the pair
`(event_id, observation_id)`.

## Entity

An entity is a stable graph anchor for a person, repository, system, service, tool, capability,
incident, dataset, document, or environment. Entity types remain namespaced strings rather than a
closed global enum. Aliases assist resolution but never replace the stable ID.

## Temporal graph edge

An edge relates two entity IDs with a namespaced relation type. `valid_from` is inclusive and
`valid_until` is exclusive or null for an open interval. Confidence and status describe the
projection, and at least one evidence reference explains why it exists.

## Claim

A claim is a derived proposition with a subject, predicate, and either an entity object or JSON
value object. It carries the same validity convention as an edge, a confidence in `[0, 1]`, a
status, derivation time, evidence references, and optional superseded claim IDs.

Claims are not silently promoted to observations. A retraction or supersession changes projected
status while preserving the original claim and its evidence.

## Query and answer

A query class identifies fact recovery, temporal state, contradiction/supersession, or capability
synthesis. Required v1 retrieval modes are exact, lexical, graph, and temporal. Vector retrieval is
not a required v1 mode.

An answer is `answered`, `abstained`, or `no_evidence`. An answered envelope requires at least one
citation. Non-answered envelopes require an abstention reason. Citations refer to exact evidence
event and observation IDs and may also name an artifact digest.

## Cross-document integrity

JSON Schema validates individual envelopes. The ledger must additionally enforce:

- referenced artifacts, events, observations, entities, and claims exist;
- observation IDs resolve within the named event;
- validity intervals are ordered;
- edge source and target entities exist;
- claim subjects and entity-valued objects exist;
- supersession graphs are acyclic; and
- answer citations belong to the evidence set selected for that query execution.

These checks are transaction and projection responsibilities, not reasons to weaken envelope
contracts.
