# Temporal graph projection and traversal

PL-05 derives a temporal capability graph only from evidence observations selected by an explicit
`praxisledger.projection_policy/v1` document. The authoritative inputs remain immutable evidence
events and observations. Entity, edge, claim, lifecycle, and conflict rows are rebuildable
projections bound to one canonical ledger revision.

## Reserved operation attributes

For the default policy, assertion observations contain exactly:

```json
{"document":{"schema_version":"praxisledger.entity/v1"}}
```

The abbreviated example identifies the envelope; the full `entity/v1`, `graph_edge/v1`, or
`claim/v1` document is required. It must cite the enclosing observation. Lifecycle observations
contain exactly one of these shapes:

```json
{"target_id":"edge_old","effective_at":"2026-03-01T00:00:00Z"}
{"target_id":"edge_old","replacement_id":"edge_new","effective_at":"2026-03-01T00:00:00Z"}
{"left_claim_id":"claim_a","right_claim_id":"claim_b","effective_at":"2026-04-01T00:00:00Z"}
```

The enclosing observation kind determines whether the first shape retracts an edge or claim, the
second supersedes an edge or claim, and the third records a claim contradiction. Unknown kinds are
ordinary evidence and are ignored by projection.

## State at an instant

An edge or claim is temporally eligible when:

```text
valid_from <= as_of and (valid_until is null or as_of < valid_until)
```

An effective retraction or supersession then makes the record inactive while preserving its
document, evidence references, and lifecycle operation. A contradiction preserves both claims as
active when their own validity and lifecycle permit; it adds `contradicted_by_claim_ids` and an
explicit conflict record rather than selecting a winner.

`include_inactive` includes records that had started by `as_of` and were later expired, retracted,
or superseded when their entities are already resolved. It does not expose future assertions and
inactive edges never expand the BFS frontier.

## Deterministic ordering and limits

Entity traversal uses minimum BFS depth, then stable entity identity. Edges use traversal depth,
source entity, target entity, relation type, and edge ID. Claims use claim ID; conflicts use the
canonical left/right claim pair, effective time, and evidence reference order.

The request hard limits are 32 start entities, depth four, 1,000 entities, 5,000 edges, 1,000
claims, and 32 relation filters. Projection hard limits are 10,000 total records and 16 MiB of
canonical serialized state, with equal or tighter limits declared in the policy. A bound breach is
an error, never truncation.

## Revision and fingerprint checks

A rebuild rechecks that the canonical ledger still equals its captured `ledger_revision` before
publishing. A traversal must name the exact current `graph_fingerprint`; the adapter also verifies
that the graph's ledger revision is still current and reconstructs the complete stored projection
before returning any result.

Graph and traversal fingerprints use canonical UTF-8 JSON and SHA-256. They cover logical ordered
content and exclude storage row IDs, paths, wall-clock generation time, and database formatting.

Historical `as_of` is a view over the current graph snapshot. It is not an API for opening an old
canonical ledger revision.
