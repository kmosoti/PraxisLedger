# ADR-011: Versioned Alpha reasoning and structural assessment

- **Status:** Accepted
- **Date:** 2026-07-22
- **Implementation milestone:** Alpha runtime correction / PL-07b
- **Supersedes in part:** [ADR-009](ADR-009-rule-planned-reasoning-and-portable-answer-projections.md), [ADR-010](ADR-010-runtime-evaluation-adapters-and-release-gates.md)

## Context

The first authenticated runtime suite preserved recall and citation integrity, but final rule
reasoning scored zero for temporal, contradiction, and abstention correctness and marked every
answer unsupported. Two different problems were mixed together.

First, the v1 planner declared graph, time, lifecycle, and contradiction operators for every query
class while dispatch still depended on explicit graph or temporal retrieval modes. Dated,
entity-anchored fact requests using exact or lexical retrieval could therefore skip operators that
their fixed plan claimed to execute. V1 also mapped an observed temporal gap to `no_evidence`, did
not retain the inactive prior side of a resolved supersession, and omitted the requested instant
from temporal answer text.

Second, `evaluation_report/v1` intentionally binds a complete answer to one support label and
scores non-answers by literal allowed reason strings. Its reviewed gold sentences are useful prose
diagnostics, but ADR-009 deliberately emits a generic subject/predicate/object claim projection.
Changing v1 assessment semantics would invalidate stored report fingerprints and make a wording
match stand in for evidence support.

These are public replay and evidence semantics. They require additive versions rather than a
silent repair. The frozen corpus, runtime profile, stored v1 capsules, and first v1 suite must
remain authenticatable.

## Decision

### Additive reasoning versions

`reason_policy/v2` and `reason_result/v2` become the default for new executions. The v1 policy,
planner, plan IDs, execution identity, result serialization, and compiler behavior remain frozen
inside the replay dispatcher. A stored v1 result therefore reconstructs its exact v1 policy and
continues to round-trip byte-for-byte. New v2 plan and execution identities cannot collide with v1.

The v2 fixed policy executes traversal when the request explicitly names graph or temporal mode,
or when it is dated and entity-anchored and the declared rule plan can produce a structured answer.
The runtime still does not parse `query_text`, invent retrieval operands, or accept caller-authored
plans. Exact and lexical retrieval remain explicit typed inputs.

`reason_result/v2` adds a replay-recomputed `answer_basis` containing:

- one closed outcome code;
- the exact selected source-claim IDs; and
- any bounded prior-to-replacement lifecycle resolution used by compilation.

The outcome code is evidence about the compiler branch, not a treatment-authored grade. Replay
reconstructs it from the recorded operators, claims, conflicts, lifecycle deltas, time, confidence,
and answer. Altering the code or basis and recomputing only the outer fingerprint still fails.

V2 temporal gaps emit a stable `abstained_temporal_absence` outcome when candidate evidence exists
but no claim is valid at `query.as_of`. Temporal answers include the canonical `as_of` instant.
Resolved supersession answers retain both the inactive prior claim and its active replacement,
render the transition, and cite both supports. Active unresolved conflicts still abstain.
`answer/v1` remains sufficient because its envelope shape does not change. SQLite v6 storage is
version-neutral and needs no migration.

### Structural evaluation report

`evaluation_report/v2` requires an independent boolean `assessment.correct` for every case,
including abstentions and `no_evidence`. The runtime adapter exposes the stored, replay-authenticated
`ReasonResult` and its exact gold-free `CaseResult` projection only after execution. The assessor
first requires those projections to match, then checks the closed outcome, structured source
claims, derived claim IDs, citations, gold-required evidence, conflict or lifecycle state, and
query time before assigning support, temporal, contradiction, or abstention correctness.

An answered text is supported when replay proves that the complete text was compiled by the fixed
claim template from the selected claims and the projected citations cover the required evidence.
The assessor does not require the generic product sentence to equal one reviewed gold sentence.
Exact and normalized match remain reported as advisory wording diagnostics. Treatments still see
only gold-free tasks and the corpus remains exclusively in the post-run harness.

### Retained suite and gate-result envelopes

`evaluation_suite/v1` already binds an open schema-version map, exact report fingerprints, source
revision, adapter versions, and runtime identities. It is retained under the new suite identity
`alpha-runtime-v2`, with exact bindings to reason-policy/result v2 and evaluation-report v2. The
loader dispatches `alpha-runtime-v1` through the frozen v1 schema and adapter map and
`alpha-runtime-v2` through the v2 map.

`evaluation_gate_policy/v2` adds the exact required suite schema map and can bind only
`alpha-runtime-v2`. The evaluator checks that map before reading thresholds. V1 policies remain
valid only for `alpha-runtime-v1`. `evaluation_gate_result/v1` is retained because it already binds
the exact policy and suite fingerprints and recomputes every decision.

### Publication boundary

The corrected runtime source was published first as
`896cad06f1665d64f77d9bad99bb961acf049909` while project status remained `mvp`. Its exact
source-bound suite was then retained unchanged in a separately reviewed policy/evidence package.
The thesis-aligned policy passes, CI recomputes the authenticated decision, and project status is
therefore promoted to `alpha`. The frozen corpus and first baseline bytes remain unchanged.

## Consequences

- New runtime executions have explicit v2 identities; old v1 replay and evidence remain valid.
- Evaluation distinguishes evidence support from sentence imitation while preserving exact-match
  diagnostics.
- Temporal absence and resolved supersession are inspectable compiler outcomes rather than inferred
  from prose.
- Suite and gate-result envelope churn is avoided because their existing fingerprints already bind
  versioned payloads completely.
- The adapter gains a narrow post-execution evidence surface, but treatments still cannot access
  gold fields or self-assess.
- Alpha promotion is supported by the separately retained source-bound v2 evidence and passing
  policy; this ADR's runtime correction alone did not change project status.

## Alternatives rejected

- **Change v1 behavior in place:** invalidates replay and evidence semantics without an explicit
  version boundary.
- **Rewrite product answers in the evaluator:** measures an adapter transformation instead of the
  runtime.
- **Compile gold sentences or query prose:** creates a benchmark-specific executable language.
- **Treat allowed status or literal reason text as structural correctness:** cannot prove the
  condition that caused the outcome.
- **Add suite/v2 or gate-result/v2 only for symmetry:** adds public versions without new envelope
  semantics.
- **Modify the frozen corpus:** hides runtime defects and destroys baseline comparability.
