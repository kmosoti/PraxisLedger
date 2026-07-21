# ADR-005: Evaluation reports are versioned public evidence contracts

- **Status:** Accepted
- **Date:** 2026-07-21
- **Implementation milestone:** Alpha quality foundation (PL-07a)

## Context

PraxisLedger needs a frozen gold corpus and deterministic metric harness before retrieval and
reasoning treatments exist. A report is intended to cross process and review boundaries: it names
the evaluated source, corpus and snapshots, adapter and policy versions, commands, environment,
per-case outcomes, aggregate metrics, and its own fingerprint. Treating that versioned JSON as an
informal implementation detail would let producers drift without a machine-checkable review
boundary.

The corpus and its inline snapshots serve a narrower purpose. They are checked-in evaluation
fixtures whose parser and review process own their shape; they are not general runtime envelopes.

## Decision

`praxisledger.evaluation_report/v1` is a public JSON Schema 2020-12 contract in the bundled schema
catalog. Version 1 requires:

- the frozen corpus identity and every case snapshot digest;
- cutoff `k`, aggregate metrics, per-case treatment outputs, independent assessments, harness
  latency measurements, and realized failure labels;
- exact source, schema, policy, and adapter versions plus direct argv, environment, and optional
  seed; and
- a SHA-256 fingerprint over canonical JSON excluding the fingerprint field itself.

Adapters receive a gold-free task containing only an opaque case identity, a direction-opaque query
identity, the query, and a frozen snapshot whose labels contain topic metadata rather than expected
direction. Expected evidence, answer text, statuses, failure labels, and scoring flags remain
private to the harness. This removes direct gold metadata but does not make the public corpus
unrecognizable; anti-gaming evaluation requires a separate held-out corpus. Adapter output cannot
provide correctness, claim-support, temporal, or contradiction labels. Those labels enter through
a separate assessment boundary. Version 1 binds exactly one
independently supplied claim assessment to the complete text of each answered output, using the
case-derived claim ID; non-answered outputs have no claim assessment. This keeps the
unsupported-claim denominator fixed and every judgment reviewable.

Adapter latency is measured around the call with a monotonic harness clock. Answer-v1 confidence
remains a policy score and is zero for `no_evidence`. Calibration, when explicitly requested,
applies only to answered outputs, requires an independent correctness label for every such output,
and records its applicable case count. Non-answered outputs never carry a correctness label.

JSON Schema enforces structural, status, query-class applicability, calibration, and size bounds.
The standard-library `parse_evaluation_report` boundary additionally reconstructs the run against
the supplied frozen corpus, recomputes all outcomes and aggregates, checks snapshot and case key
sets, verifies the supplied canonical fingerprint before numeric reconstruction, and compares the
rebuilt and supplied canonical JSON exactly. Answer-v1 citation cardinality is bound to the actual
treatment status: answered outputs contain at least one citation and `no_evidence` outputs contain
none. Direct and parsed citation sequences share a 100-item pre-iteration bound. Non-finite numbers,
negative zero, and integer-for-float representation substitutions cannot become verified reports.
Corpus files, cases, snapshots, provenance maps, commands, arguments, and report sequences all have
explicit upper bounds.

Corpus and snapshot versions remain evaluation-fixture contracts in PL-07a. Promoting either to a
general public schema requires a later versioning decision.

## Consequences

- Reports can be validated from an installed wheel and compared without importing implementation
  dependencies; semantic parsing additionally requires the exact frozen corpus named by the
  report.
- Schema or semantic changes require a new report version and fixtures instead of silent field
  drift.
- Reports are larger because they retain per-case evidence, but failures and aggregate metrics are
  independently reviewable.
- The harness can validate fixtures and metric behavior before a retriever or reasoner exists.
- PL-07a establishes no performance threshold and makes no calibrated-probability claim.

## Alternatives rejected

- **Keep the report as internal dataclass JSON:** contradicts its cross-process version marker and
  leaves downstream evidence without a stable contract.
- **Let adapters self-report labels and latency:** lets the treatment grade and time itself.
- **Publish corpus and snapshot as general schemas now:** expands a frozen evaluation fixture into
  runtime policy before a consumer requires that boundary.
