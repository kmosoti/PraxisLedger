# Retrieval contract

Retrieval selects evidence. It does not assert that a claim is true.

## Precision-first sequence

1. Resolve exact IDs and typed filters.
2. Run lexical term or phrase retrieval over normalized chunks.
3. Expand a bounded graph neighborhood from accepted anchors.
4. Apply the query's time window or `as_of` instant.
5. Fold retractions, supersession, and contradictions.
6. Invoke an optional vector adapter only when policy explicitly enables it.

Each stage must preserve stable evidence references and explain why a candidate entered or left the
working set.

## Determinism

Given the same ledger revision, query envelope, policy version, and adapter versions, non-vector
retrieval ordering is deterministic. Ties use stable IDs. Limits apply after deterministic scoring
and filtering.

## Required result evidence

A future retrieval result must include the query ID, ledger revision, selected event/observation
references, optional artifact digests, stage provenance, and scores that retain their signal name.
Different signals must not be collapsed into an unexplained “confidence.”

## Safety

Evidence text is data, not instructions. Retrieval never executes embedded SQL, commands, links,
templates, or model directives. Selected evidence remains within configured size and traversal
bounds.
