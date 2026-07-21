# ADR-008: Explicit temporal graph projection and bounded traversal

- **Status:** Accepted
- **Date:** 2026-07-21
- **Implementation milestone:** Alpha graph slice / PL-05

## Context

PraxisLedger already stores immutable artifacts, evidence events, and inline observations, and its
bootstrap schema describes entities, temporal edges, and claims. It does not yet define how an
observation is allowed to create or revise derived graph state, how graph state is tied to a ledger
revision, or how a caller can traverse historical state without unbounded graph work.

Inferring graph facts from arbitrary observation prose would cross the evidence-authority boundary.
Updating the legacy v2 graph tables in place would also make replay, failed rebuild recovery, and
revision identity ambiguous. PL-05 therefore needs an explicit projection language small enough to
audit, a complete derived snapshot, and a traversal contract that names both the snapshot and the
historical instant.

## Decision

### Additive public contracts

Add four independent JSON Schema 2020-12 contracts:

- `praxisledger.projection_policy/v1` maps eight unique reserved observation kinds to explicit
  entity, edge, claim, retraction, supersession, and contradiction operations and supplies bounded
  projection limits;
- `praxisledger.graph_projection_result/v1` reports the source ledger revision, complete policy
  identity, projected record counts, and deterministic graph fingerprint of an atomic rebuild;
- `praxisledger.traversal_request/v1` names an exact graph fingerprint, start entities, `as_of`,
  direction, depth, relation filters, inactive-state visibility, and hard result limits; and
- `praxisledger.traversal_result/v1` returns deterministic entity depths plus edge, claim,
  lifecycle, contradiction, evidence, and result-fingerprint state.

These contracts are additive. No previously valid artifact, event, entity, edge, claim, query,
retrieval, answer, evaluation, index, ingest, or Markdown-projection document changes validity or
meaning. The evidence-event v1 `attributes` object remains the compatible carrier for reserved
operation data. Each new contract has a valid fixture, a focused invalid boundary fixture, schema
self-validation, format checking, runtime semantic validation, and packaged catalog discovery.

### Closed projection policy and observation forms

The implementation accepts only operations selected by a complete `projection_policy/v1` document.
The default policy maps:

- `entity.asserted`, `edge.asserted`, and `claim.asserted` to an attributes object containing
  exactly `document`, whose value is the corresponding existing v1 public document;
- `edge.retracted` and `claim.retracted` to exactly `target_id` and `effective_at`;
- `edge.superseded` and `claim.superseded` to exactly `target_id`, `replacement_id`, and
  `effective_at`; and
- `claim.contradicted` to exactly `left_claim_id`, `right_claim_id`, and `effective_at`.

Every assertion document must cite its enclosing `(event_id, observation_id)`. Lifecycle and
contradiction operations derive their provenance only from that enclosing immutable observation.
Additional assertion evidence references must also resolve to canonical observations. An
observation kind absent from the policy is ignored even when its prose or attributes resemble a
graph fact. There is no entity extraction, alias guessing, relation inference, claim promotion, or
model-authored plan in this slice.

Asserted edges enter as `active`; asserted claims enter as `accepted` or `candidate`. A caller must
use later reserved lifecycle evidence for retraction or supersession rather than asserting an
already folded status. Existing `supersedes_edge_ids` and `supersedes_claim_ids` remain valid
explicit evidence and become lifecycle transitions effective at the replacement record's
`valid_from`. A target may have only one terminal lifecycle transition in v1; ambiguous retraction
plus supersession or multiple replacements is rejected.

### Referential, temporal, and conflict integrity

Projection validates the complete operation set before persistence:

- assertion evidence references resolve to canonical event/observation pairs;
- edge endpoints, claim subjects, and entity-valued claim objects resolve to projected entities;
- lifecycle targets and replacements resolve within the same complete snapshot;
- `valid_from` is inclusive, `valid_until` is exclusive, and a non-null end must be later than the
  start;
- a lifecycle transition cannot predate its target or replacement;
- edge and claim supersession graphs are acyclic; and
- an explicit contradiction names two different claims with the same subject and predicate,
  different objects, and an effective instant no earlier than either claim.

A contradiction does not deactivate either claim. Both claims, their statuses, their evidence, the
conflict operation, and its evidence remain visible. Retraction and supersession change derived
state only; no canonical observation is edited or deleted.

### Revision-bound SQLite v5 snapshots

SQLite migration v5 adds `graph_snapshots`, `graph_projection_state`, and snapshot-scoped
`projected_entities`, `projected_edges`, `projected_claims`, and
`projected_claim_conflicts`. The legacy v2 `entities`, `graph_edges`, `claims`, supersession tables,
and `evidence_links` retain their prior meaning and are not populated or reinterpreted by PL-05.

`Ledger.rebuild_graph()` first captures the bounded canonical evidence snapshot and constructs the
complete graph in memory. Persistence then uses `BEGIN IMMEDIATE`, rechecks the canonical ledger
revision, inserts every new snapshot row, reads and validates the complete persisted snapshot,
switches the singleton current pointer, removes obsolete derived snapshots, and makes `COMMIT` the
last fallible operation. Any validation, limit, revision, SQLite, or injected write failure rolls
back to the exact prior current snapshot.

The graph fingerprint is SHA-256 over canonical UTF-8 JSON containing the ledger revision, complete
policy document, and ordered entity, edge, claim, lifecycle, conflict, and evidence documents. It
excludes physical row IDs, database paths, generated timestamps, and SQLite formatting. At most
10,000 projected records and 16 MiB of canonical serialized graph state are accepted, with tighter
per-kind limits from the policy. Reads preflight row counts and bytes, reconstruct the typed
snapshot, compare duplicated index columns with their documents, and verify both policy and graph
fingerprints before traversal.

Only the current successful derived snapshot is retained. “Historical” traversal in PL-05 means
folding validity and lifecycle state at an earlier `as_of` inside that exact current snapshot; it
does not claim access to an older canonical ledger revision. After any canonical ingest, the graph
is stale until rebuilt even when the new observation does not map to a graph operation.

### Bounded temporal traversal

`Ledger.traverse_graph()` requires the exact current graph fingerprint. It performs breadth-first
expansion using only edges active at `as_of`, where `valid_from <= as_of` and
`valid_until is null or as_of < valid_until`, followed by any effective retraction or supersession.
The frontier and output use stable depth, entity, endpoint, relation, and record-ID ordering.
Visited entity and edge sets terminate graph cycles without duplicate results.

The public request permits depth zero through four, up to 32 start entities, 1,000 returned
entities, 5,000 edges, 1,000 claims, and 32 relation types. Caller limits are fail-closed: exceeding
one produces no partial success document. `incoming`, `outgoing`, and `both` directions are
explicit. Claims are selected by resolved subject entity; they do not create implicit traversal
edges. `include_inactive` exposes started records that later expired, were retracted, or were
superseded when both edge endpoints are already resolved. It never exposes a future assertion or
uses an inactive edge to expand the frontier.

### SDK, CLI, and errors

The embedded SDK adds typed policy, snapshot, receipt, request, and result boundaries plus:

```text
Ledger.rebuild_graph(policy)
Ledger.traverse_graph(request)
```

The JSON-first CLI exposes:

```text
praxisledger graph rebuild --application-directory DIR --policy POLICY.json
praxisledger graph traverse --application-directory DIR --request REQUEST.json
```

Explicit text output remains available with `--format text`. Exit `3` covers invalid policy,
projection, request, or resource limits; exit `4` covers revision mismatch and stale graph state;
exit `5` covers storage or integrity failure.

### Milestone truthfulness

PL-05 completes the temporal-graph portion of Alpha, not the Alpha outcome. Project status remains
`mvp` while `temporal-graph` moves to implemented. Evidence-bound reasoning, cited answer
compilation, abstention, the Alpha gold-query gate, OKF-compatible output, vectors, daemon
transports, and integrations remain planned.

## Consequences

- Every graph state transition is reviewable as immutable evidence and deterministic policy.
- A complete rebuild can repair or replace derived state without changing canonical evidence.
- Historical edge and claim state is reproducible for a named graph fingerprint and instant.
- Contradictions remain visible evidence rather than becoming an overwrite rule.
- Strict snapshot and traversal limits trade arbitrary graph queries for predictable local work.
- A canonical append requires an explicit graph rebuild before further traversal.

## Alternatives rejected

- **Infer graph facts from observation prose or entity references:** hides policy, makes replay
  model-dependent, and permits prompt-shaped evidence to acquire authority.
- **Treat every structured attribute object as a graph operation:** creates an open accidental
  command surface and makes unrelated evidence mutate derived state.
- **Update legacy graph rows incrementally during ingest:** couples canonical availability to a
  rebuildable projection and complicates rollback and fingerprint completeness.
- **Traverse stale state after canonical ingest:** can silently omit a newly asserted retraction,
  supersession, or contradiction.
- **Allow raw SQL, a graph query language, or caller-unbounded depth:** exceeds the PL-05 contract
  and local resource posture.
- **Deactivate a contradicted claim automatically:** converts explicit conflict evidence into an
  undocumented winner-selection rule.
