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

Evaluation-report v2 assigns support and correctness only after execution. For final reasoning,
the assessor cross-checks the exact adapter output against its replay-authenticated v2 capsule,
structured source claims, citations, outcome code, conflict or lifecycle state, and query time.
Exact and normalized answer matches remain wording diagnostics; they are not substitutes for
evidence support.

Calibration:

- Brier score;
- reliability bins per query class; and
- the gap between stated confidence and observed correctness.

Before labeled calibration exists, confidence is reported as a policy score and no calibration
claim is permitted.

## Baselines

Runtime evaluation uses one separately versioned, corpus-bound profile of structured materialization
and authored retrieval operands. It does not compile query prose or expose gold expectations to a
treatment. Every case is prepared in its own temporary ledger through normal ingest, index, and
graph boundaries before timing begins.

Run snapshot-exact, FTS5-only, combined exact plus FTS5, graph expansion, graph plus temporal
filtering, graph plus temporal and contradiction evidence, then fixed rule reasoning in that exact
order. Snapshot-exact is an oracle-style storage upper bound because query/v1 does not carry exact
selectors; it is not natural query resolution. Every later treatment reports current-minus-previous
deltas with explicit metric direction and null preservation. Vector, context-compression, and
native-acceleration experiments require the same frozen corpus and must report both gains and
regressions.

## Release priorities

Precision, citation integrity, unsupported-claim rate, temporal correctness, and correct abstention
gate release claims before broad recall. A missing answer is preferable to an unsupported answer.

Thresholds are set only after the initial corpus produces a baseline. The source-foundation package
therefore verifies corpus, profile, adapter, report, suite, and gate-engine integrity without
inventing performance targets or promoting project status. An exact baseline, explicit owner policy
approval, checked-in evidence, and a passing CI gate are separate prerequisites for Alpha.

The first exact v1 baseline is checked in at source revision
`0aa6906c565f19214bd69230635a6f4f8588a952`. It satisfies the baseline and evidence prerequisites,
but its final reasoning treatment reports an unsupported-claim rate of `1.0` and zero temporal,
contradiction, and abstention correctness. It is therefore evidence for threshold selection and
bounded runtime follow-up, not evidence that Alpha has passed. The v2 correction retains those
bytes unchanged. Owner policy approval, source-bound v2 evidence, and a passing CI gate remain
outstanding in the source correction itself.

The separately reviewed Alpha exit package retains the exact v2 suite from published source
revision `896cad06f1665d64f77d9bad99bb961acf049909`. Its approved policy requires final rule
reasoning to preserve at least `0.8` evidence precision, `1.0` recall and citation integrity,
`1.0` temporal, contradiction, and abstention correctness, and `0.0` unsupported claims. All
seven checks pass. CI authenticates the retained suite, recomputes the decision, and byte-compares
the result. Latency and wording remain non-binding, and calibration remains unavailable. These
artifacts satisfy the Alpha evidence, policy, and enforcement prerequisites without changing the
weak v1 evidence.

## Reproducibility

Every report names the source revision, schema versions, ledger snapshot digest, runtime-profile
policy version, adapter versions, environment, seed where relevant, canonical relative argv, and
per-case ledger, index, graph, plan, and result fingerprints. An authenticated suite additionally
binds physical corpus bytes, ordered report bytes and fingerprints, and treatment deltas. Temporary
physical paths never enter fingerprints. Real latency is authenticated and advisory but is not
expected to serialize identically across hosts. Pre- and post-compression contexts are retained for
any synthesis experiment.
