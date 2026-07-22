# Evaluation corpus v1

`corpus-v1.json` is a frozen, runtime-independent gold corpus. It intentionally contains no
retriever output or performance threshold. Reviewers can validate its public query envelopes,
inline ledger snapshots, expected evidence, answer shapes, permitted abstentions, and failure
labels before retrieval or reasoning implementations exist.

`config/evaluation/runtime-profile-v1.json` is a separate executable bridge bound to this corpus's
semantic digest. It declares structured entities, claims, lifecycle relationships, authored exact
selectors, lexical clauses, and canonical reasoning modes without changing this file or exposing
gold expectations to a treatment. Capability-synthesis cases explicitly add the temporal mode
required by the real reasoning contract; no query prose is compiled. The profile is product input
for the evaluation adapter, not a replacement gold corpus.

The eight cases cover all four query classes and the relevant positive, negative, temporal,
contradiction, and abstention directions:

| Query class | Required directions |
|---|---|
| Capability synthesis | positive, abstention |
| Contradiction and supersession | contradiction resolution, unresolved-conflict abstention |
| Fact recovery | positive, negative |
| Temporal state | as-of recovery, missing-period abstention |

Every snapshot digest is the SHA-256 fingerprint of its canonical `schema_version` and `evidence`
object. The corpus digest covers the complete canonical corpus, including those snapshot digests.
Case and query IDs are opaque sequence identifiers, snapshot labels describe topics rather than
evaluation direction, and all IDs, labels, and expected lists are sorted so review diffs remain
stable. This removes direct gold metadata from treatment inputs. It does not claim that a public
corpus can prevent a treatment from recognizing and hard-coding published query or evidence text;
an anti-gaming benchmark would require a separate held-out corpus.

The harness reports calibration only when every evaluated case supplies an observed correctness
label. Unlabeled runs retain confidence as a policy score and emit no Brier or reliability claim.

Treatment output, independent assessment labels, and harness timing are separate inputs. An
adapter sees only the case identity, public query, and frozen snapshot; all gold expectations and
scoring policy remain private to the harness. The adapter cannot grade or time itself. Citation
integrity requires every citation to resolve in the frozen snapshot and to appear in the adapter's
selected evidence set. Answer-v1 cardinality is enforced against the treatment's actual status:
`answered` has at least one citation and `no_evidence` has none. Direct and parsed result citation
sequences are capped at 100 values before their elements are inspected.

Evaluation-report v1 treats each answered text as one atomic claim. An independent assessor binds
the complete text to its deterministic case-derived claim ID and supplies one support judgment;
non-answered outputs have no claim or correctness assessment. This fixes the unsupported-claim
denominator and leaves the exact assessed text in the report. Multi-claim decomposition would
require a later versioned contract rather than changing v1 silently.

Answer-v1 confidence is zero for `no_evidence`. Optional Brier and reliability metrics use only
answered outputs and require an independent correctness label for every such output; reports state
the calibration case count. Abstention correctness is calculated only over gold cases whose
expected disposition is `abstained` or `no_evidence`.

`praxisledger.evaluation_report/v1` is a bundled public schema. Reports retain cutoff `k`, per-case
outputs, independent assessments, measured latency, realized failure labels, aggregate metrics,
complete provenance, and a self-verifiable canonical-JSON fingerprint. PL-07a defines no
performance threshold; baseline comparisons and gates belong to PL-07b.

The public schema enforces bounded structural and applicability rules. The standard-library report
parser then reconstructs the run against this exact corpus and recomputes case outcomes, aggregate
metrics, snapshot keys, and the fingerprint so cross-field tampering cannot pass as report evidence.
It verifies the supplied body fingerprint before numeric reconstruction and then compares canonical
JSON representations exactly, rejecting numeric representation substitutions and negative zero.

Evaluation-report v2 is additive. It requires a boolean correctness judgment for every outcome and
lets the runtime assessor authenticate final reasoning against reason-result/v2 structure instead
of literal answer or abstention prose. The frozen expected answer remains available for exact and
normalized diagnostics. It is not exposed to a treatment and is not compiled into product output.

PL-07b adds public runtime-profile, evaluation-suite, gate-policy, and gate-result contracts. One
suite runs seven fixed treatments against isolated temporary SQLite ledgers and authenticates the
semantic and physical corpus identities, source revision, relative argv, report bytes, metrics,
deltas, and per-case runtime fingerprints. Initial suites disable calibration. Numeric Alpha
thresholds, checked-in evidence, CI enforcement, and status promotion follow only after an exact
source-bound suite and an explicit owner policy checkpoint. Suite v1 dispatches the preserved
`alpha-runtime-v1` evidence and current `alpha-runtime-v2` schema maps separately.
