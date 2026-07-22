# ADR-009: Fixed rule-planned reasoning and portable answer projections

- **Status:** Accepted
- **Date:** 2026-07-21
- **Implementation milestone:** Alpha reasoning slice / PL-06
- **Versioned follow-up:** [ADR-011](ADR-011-versioned-alpha-reasoning-and-structural-assessment.md)

## Context

PL-05 supplies an immutable evidence ledger, exact and lexical retrieval, and an explicit temporal
graph with bounded historical traversal. The repository also has query and answer schemas, but a
`query/v1` contains human intent rather than exact lookup operands, and no runtime yet binds a
query, selected evidence, graph state, answer, and replay identity.

Compiling query prose into FTS syntax or a plan would make natural language executable. Answering
from arbitrary observation bodies would also promote prose into a claim without an explicit graph
operation. A model-authored planner would make the first reasoning boundary nondeterministic before
there is an evaluation gate. PL-06 therefore needs a closed rule planner, a structured-claim-only
answer policy, and a complete replay capsule.

Portable output has a separate ambiguity. “OKF-compatible” does not mean inventing a new canonical
store or claiming a full navigable knowledge bundle. The Open Knowledge Format v0.1 draft defines
concepts as standard Markdown files with YAML frontmatter and requires a non-empty `type`; producer
extensions are allowed. PL-06 can implement one answer concept document while deferring bundle
topology.

## Decision

### Additive contracts and executable operands

Add four independent JSON Schema 2020-12 contracts:

- `reason_policy/v1` exposes the built-in planner, limits, structured-claim-only policy, identity
  compression, and disabled model adapter for inspection;
- `reason_request/v1` binds an unchanged `query/v1` to an exact ledger revision and an explicit
  `retrieval_request/v1` whenever exact or lexical work is requested;
- `reason_result/v1` separates typed failures from complete successful execution capsules; and
- `reason_projection_result/v1` receipts deterministic Markdown or OKF v0.1 answer bytes.

The existing query, answer, claim, retrieval, traversal, and evidence-projection v1 contracts keep
their meanings and validity. Query prose is never converted into exact selectors, FTS terms,
phrases, SQL, or a plan. The wrapper cross-validates revision, limit, mode, and operand presence.

### Fixed rule planner

`praxisledger.rule-planner/v1` maps each of `fact_recovery`, `temporal_state`,
`contradiction_supersession`, and `capability_synthesis` to one ordered operator chain. The chains
declare entity resolution, exact lookup, lexical retrieval, graph expansion, temporal/lifecycle and
contradiction folding, evidence aggregation, structured claim selection, lifecycle deltas, answer
compilation, and abstention as applicable.

Callers cannot submit a policy or operator list, inject an operator, or change order. Requested mode
order is canonicalized. Graph and temporal modes require explicit `as_of` and entity anchors. The
runtime selects the exact current graph fingerprint and constructs its own bounded traversal. A
lexical mode requires the exact current index fingerprint.

### Structured-claim-only answers

Retrieval selects immutable observations and seeds active graph claims in the bounded traversal.
An explicit active conflict touching a seeded claim expands selection to both endpoints,
transitively, so retrieval cannot silently select a winner. Observation bodies remain inert
context; the compiler renders only an explicit claim subject, predicate, and scalar or entity
object.

An answer includes only selected claim IDs and citations that resolve inside selected evidence.
Confidence is the minimum selected claim policy score, not a calibrated probability. A requested
minimum is enforced. Active unresolved conflict always abstains. No selected evidence returns
`no_evidence` with zero confidence and no citations. Evidence without a supported structured claim,
an unsupported object, low confidence, incompatible values, or a query-class multiplicity failure
returns `abstained` with a stable reason and preserved context.

Lifecycle deltas are transitions already represented by PL-05 claim lifecycle evidence and
effective at `as_of`; they are not an arbitrary diff between two ledger revisions.

### Immutable SQLite v6 execution capsules

SQLite migration v6 adds `reasoning_executions`. The table is derived state and is excluded from
canonical `ledger_revision`. An execution ID hashes the canonical request, fixed plan, recorded
retrieval/traversal outputs, and index/graph identities. A successful result additionally records
selected evidence, source claims, conflicts, lifecycle deltas, identical pre/post context records,
the answer, null model execution, and a self-excluding result fingerprint.

Persistence replays the prepared result, begins an immediate transaction, rechecks the canonical
revision and every selected observation and artifact, inserts canonical JSON, performs exact
readback, and commits last. Repeating the same execution is byte-idempotent. An identity collision
with different bytes, revision race, missing citation, resource limit, or write/readback failure
rolls back without a partial execution.

Stored reads preflight bytes, require UTF-8 JSON without duplicate keys or non-finite numbers,
bound depth and nodes, compare duplicated metadata columns, revalidate policy/plan/context, validate
the complete nested retrieval/traversal contracts and their request/revision/graph/time identities,
check every self-fingerprint, and rerun pure answer compilation. Replay uses the recorded capsule
rather than a historical index or graph. Later canonical evidence blocks new execution at the old
revision but does not invalidate replay.

### SDK, CLI, and projection

The SDK adds:

```text
Ledger.reason(request)
Ledger.replay_reasoning(execution_id)
Ledger.project_reasoning(execution_id, ledger_revision, kind, output_path)
```

The JSON-first CLI adds `reason --request`, `reason --replay`, and `project reasoning`. Stable
failures distinguish invalid input/resource limits, revision/replay/output conflicts, stale derived
state, and storage failure.

Markdown and OKF output replay-check the capsule and require its exact source revision. They write a
new bounded UTF-8 file with mode `0600`, reject symlinked parents and existing targets, and publish
through an exclusive atomic link. Both formats preserve outcome, confidence semantics, structured
claims, citations, abstention, plan/policy identity, and execution fingerprints while rendering
untrusted text as indented data.

The OKF surface is one v0.1 concept Markdown file with a non-empty `type`, standard Markdown body,
and `praxisledger_*` producer metadata. Citation links use local `praxisledger://evidence/...`
identifiers. Multi-file bundle navigation is deferred.

### Milestone truthfulness

PL-06 moves `evidence-bound-reasoning` and `okf-compatible-projection` to implemented. Project
status remains `mvp`; the independently reviewed PL-07a corpus is not edited, and PL-07b must still
run the real reasoner and satisfy the Alpha evaluation gate. Vectors, compression experiments,
model execution, daemon transports, and integrations remain planned.

## Consequences

- Every answer is traceable to explicit structured claims and immutable observations.
- Natural-language intent and executable retrieval operands have separate contracts.
- Replay remains deterministic after canonical appends without retaining old derived indexes.
- Contradictions remain visible and block winner selection.
- The generic answer template is intentionally less fluent than free-form generation.
- Execution capsules add bounded derived storage but do not change canonical evidence identity.
- OKF interoperability begins with a reviewable concept document, not an overstated bundle.

## Alternatives rejected

- **Compile `query_text` into FTS or graph operands:** makes prose executable and replay dependent on
  an implicit parser.
- **Answer directly from observation prose:** creates unsupported claims and makes prompt-shaped
  evidence authoritative.
- **Allow caller-authored plans:** expands a small audited policy into an open execution language.
- **Choose one side of an active contradiction:** hides conflict evidence behind an undocumented
  precedence rule.
- **Use a model for planning or compilation:** adds nondeterminism and dependency surface before the
  evaluation boundary exists.
- **Replay by querying the current graph/index:** cannot reproduce the exact context after append.
- **Write answers back as observations:** collapses derived output into canonical evidence.
- **Claim a complete OKF bundle:** exceeds the implemented single-concept v0.1 surface.

## References

- [Open Knowledge Format v0.1 draft specification](https://github.com/GoogleCloudPlatform/knowledge-catalog/blob/main/okf/SPEC.md)
