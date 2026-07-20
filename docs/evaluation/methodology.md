# Evaluation methodology

Evaluation distinguishes retrieval quality from answer quality and published confidence.

## Gold corpus

Each fixture belongs to one query class:

- fact recovery;
- temporal state;
- contradiction and supersession; or
- capability synthesis.

A fixture records the query envelope, ledger snapshot, expected supporting evidence IDs, allowed
answer shape, allowed abstentions, and failure labels. Corpus changes are reviewed independently
from runtime changes so the system cannot grade itself by rewriting expected evidence.

## Metrics

Retrieval:

- evidence precision at k;
- evidence recall at k;
- exact and normalized match where applicable; and
- p50 and p95 latency.

Reasoning:

- unsupported-claim rate;
- temporal correctness;
- contradiction-resolution correctness;
- abstention correctness; and
- citation integrity.

Calibration:

- Brier score;
- reliability bins per query class; and
- the gap between stated confidence and observed correctness.

Before labeled calibration exists, confidence is reported as a policy score and no calibration
claim is permitted.

## Baselines

Measure exact-only and FTS5-only retrieval before graph expansion. Measure graph and temporal
operators as incremental treatments. Vector, context-compression, and native-acceleration
experiments require the same frozen corpus and must report both gains and regressions.

## Release priorities

Precision, citation integrity, unsupported-claim rate, temporal correctness, and correct abstention
gate release claims before broad recall. A missing answer is preferable to an unsupported answer.

Thresholds are set only after the initial corpus produces a baseline; until then, CI verifies
fixture and harness integrity rather than inventing performance targets.

## Reproducibility

Every report names the source revision, schema versions, ledger snapshot digest, policy version,
adapter versions, environment, seed where relevant, and exact commands. Pre- and post-compression
contexts are retained for any synthesis experiment.
