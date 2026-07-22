# ADR-010: Runtime evaluation uses gold-blind adapters and authenticated release gates

- **Status:** Accepted
- **Date:** 2026-07-21
- **Implementation milestone:** Alpha evaluation foundation (PL-07b)
- **Versioned follow-up:** [ADR-011](ADR-011-versioned-alpha-reasoning-and-structural-assessment.md)

## Context

ADR-005 made the frozen corpus and `evaluation_report/v1` the review boundary for evaluation.
The corpus deliberately describes query intent without executable exact selectors or lexical
clauses. Its capability-synthesis cases also predate the runtime rule that requires temporal mode.
Running those fixtures through the embedded ledger therefore needs an explicit bridge, but that
bridge cannot read gold expectations, compile query prose, rewrite product answers, or create a
second evaluation-only reasoner.

Release decisions have a separate problem. A report can be internally authentic while still being
the wrong corpus, source revision, treatment, or policy. Numeric thresholds chosen before a real
baseline would encode guesses as product claims. Variable wall-clock performance is also not a
portable correctness property.

## Decision

### Gold-blind runtime profile

`praxisledger.evaluation_runtime_profile/v1` is an additive public contract bound to the exact
semantic corpus digest. For every case it declares only the structured entities, claims, lifecycle
relationships, exact selectors, lexical operands, and reasoning modes needed to translate the
public query and snapshot into existing runtime operations. It contains no expected evidence,
allowed answer status, answer text, assessment, correctness flag, or failure label.

The profile is separately fingerprinted and reviewable. Exact and lexical operands are authored
data; query prose is never compiled into selectors. The only mode repair in v1 is explicit and
deterministic: capability-synthesis cases add temporal mode because the real reasoning contract
requires graph, temporal, and exact or lexical mode. Other reasoning modes equal the corpus modes.
Every case must still declare lexical operands because the fixed suite always executes the
`fts5-only` and `exact-fts5` treatments, even when lexical mode is not part of that case's final
reasoning request. Rejecting `lexical: null` is a pre-publication v1 contract correction, not a
versioned compatibility break.

Each case gets an isolated temporary SQLite v6 ledger. Frozen source observations retain their
event and observation IDs, bodies, timestamps, labels, status, and validity metadata. The bridge
adds separately named control observations for entity, claim, supersession, and contradiction
projection, then calls the ordinary `Ledger.ingest_event`, `Ledger.rebuild_index`, and
`Ledger.rebuild_graph` boundaries. Temporary ledgers never share or mutate a user ledger and are
removed after the suite.

The suite runner derives an immutable ordered tuple of `EvaluationTask` values before constructing
an adapter. Adapter construction, materialization, and execution receive that gold-free tuple and
the gold-free profile, never an `EvaluationCorpus` or `EvaluationCase`. The corpus is retained only
by the harness and the post-run assessor. Before deriving the tuple, both suite generation and
authenticated-suite loading require the profile's corpus ID and digest to equal the supplied
corpus; removing gold from the adapter input does not weaken exact corpus binding.

### Fixed treatment suite

Version 1 runs these treatments in this exact order:

| Treatment | Runtime boundary | Interpretation |
|---|---|---|
| `snapshot-exact` | `Ledger.retrieve` exact selectors | Oracle-style storage upper bound; not query resolution |
| `fts5-only` | `Ledger.retrieve` lexical operands | Lexical baseline |
| `exact-fts5` | `Ledger.retrieve` exact plus lexical | Combined retrieval baseline |
| `graph-expansion` | retrieval plus `Ledger.traverse_graph` | Graph expansion without active-time filtering |
| `graph-temporal` | retrieval plus graph traversal | As-of active-claim filtering |
| `graph-temporal-contradiction` | retrieval plus graph traversal | Temporal graph with explicit conflict evidence |
| `rule-reasoning` | `Ledger.reason` | Unmodified fixed-plan answer, citations, status, and confidence |

Ledger preparation occurs before the timed `EvaluationAdapter.evaluate` call. The PL-07a harness
owns the monotonic clock. A post-treatment assessor sees outputs only after execution and supplies
bounded support, temporal, and contradiction judgments. Treatments cannot time or grade
themselves. Support requires the reviewed answer plus its required evidence; temporal and
contradiction judgments require the reviewed disposition and content, not merely an allowed status
with evidence somewhere in the retrieval set. Graph traversal uses a nonzero edge budget. The
contradiction treatment emits a deterministic unresolved-conflict disposition when the real graph
returns active conflicts, so its intervention is observable separately from temporal filtering.
Initial runtime suites disable calibration, so Brier score, reliability bins, and
confidence-accuracy gap remain unavailable rather than implying probability calibration.

### Authenticated suite and gate evidence

`praxisledger.evaluation_suite/v1` binds the ordered reports to the semantic and physical corpus
digests, exact source revision, runtime-profile fingerprint, schema and environment versions,
canonical relative argv, and per-case ledger, index, graph, reason-plan, and reason-result
fingerprints. Each report byte digest and report fingerprint is checked. Metric deltas are
current-minus-previous, preserve null, name the metric direction, and classify gains and
regressions without treating lower-is-better metrics backwards. Suite fingerprints do not contain
temporary physical paths. Real latency remains authenticated evidence but is not expected to be
byte-identical across hosts.

`praxisledger.evaluation_gate_policy/v1` binds one corpus and fixed suite order to minimum or
maximum metric rules and optional prior-treatment regression allowances. Comparator direction is
validated. Latency is advisory unless a policy explicitly marks it binding.
`praxisledger.evaluation_gate_result/v1` binds the exact policy fingerprint, suite fingerprint,
source revision, metric values, named baseline treatment, comparisons, and decision. Missing or
null required values fail; stale identities, inverted comparisons, malformed numbers, altered
reports, and unauthenticated fingerprints are rejected. The public SDK gate boundary recomputes
the supplied suite and policy fingerprints before reading any metric values and accepts only suite
objects produced by the runner or complete suite parser plus policy objects produced by the policy
parser. A directly constructed object with a self-consistent top-level hash is not authenticated
evidence.

The JSON-first CLI exposes `evaluate run-suite`, `evaluate verify-suite`, and `evaluate gate`.
Inputs are bounded regular files. Outputs are fresh-only and never overwrite an existing path.
Run-suite provenance rejects absolute or parent-traversing paths so machine-specific physical
locations cannot enter report or suite fingerprints. A report bundle is fully validated and
written to a fresh sibling staging directory before an atomic no-replace directory rename publishes
it. A destination created concurrently is preserved and publication fails. Platforms without the
required no-replace primitive fail closed. Failed writes remove staging state and never leave a
partial final output that blocks a clean retry.

### Threshold checkpoint

This foundation selects no numeric Alpha threshold, promotes no milestone, and enables no CI
release gate. The first exact baseline must be generated from the published source-foundation
commit. The owner then reviews the raw gains, regressions, nulls, and realized failure labels and
approves a versioned policy. Checked-in evidence, CI enforcement, Alpha status, and issue closure
belong to that second package.

## Consequences

- Runtime evaluation exercises the same embedded ledger, retrieval, graph, and reasoning code used
  by callers; there is no benchmark-only answer path.
- The profile adds maintenance cost, but every otherwise implicit translation decision is versioned
  and reviewable without contaminating the gold corpus.
- Exact retrieval is useful as an oracle-style storage bound but cannot be presented as natural
  query performance.
- Reports are intentionally verbose because source, environment, commands, identities, raw
  outcomes, failures, and deltas remain independently auditable.
- A weak baseline remains visible. Threshold policy follows evidence instead of fitting the
  adapter to a desired release result.

## Alternatives rejected

- **Give the adapter the full corpus case:** exposes expected evidence, statuses, and scoring flags
  to the treatment.
- **Compile exact or lexical operands from query prose:** makes benchmark behavior depend on a
  hidden, unversioned parser and invites gold-specific phrase matching.
- **Rewrite `Ledger.reason` output to match gold:** measures a benchmark post-processor rather than
  the product boundary.
- **Share one ledger across treatments:** permits order-dependent state and invalidates treatment
  identity comparisons.
- **Set thresholds before the first baseline:** turns an unmeasured preference into a release
  claim.
- **Make latency binding by default:** confuses host variability with deterministic correctness.
