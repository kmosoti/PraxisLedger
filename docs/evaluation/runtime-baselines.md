# Runtime baselines and gate evidence

PL-07b evaluates the frozen PL-07a corpus through the real embedded runtime. This document defines
how to generate and authenticate evidence; it does not define an Alpha threshold.

## Generate one exact suite

Run from the repository root at the exact commit being evaluated. Paths in `run-suite` must be
relative, contain no `..` component, and name a fresh output directory. This keeps physical machine
paths out of authenticated fingerprints.

```bash
SOURCE_REVISION="$(git rev-parse HEAD)"
OUTPUT_DIRECTORY=".praxisledger/runtime-baseline-${SOURCE_REVISION}"

uv run praxisledger evaluate run-suite \
  --corpus fixtures/evaluation/corpus-v1.json \
  --profile config/evaluation/runtime-profile-v1.json \
  --source-revision "$SOURCE_REVISION" \
  --output-directory "$OUTPUT_DIRECTORY"
```

The output directory is fresh-only. Current source emits `alpha-runtime-v2` in the retained
`evaluation_suite/v1` envelope plus one `evaluation_report/v2` document for each treatment:

1. `snapshot-exact.json`;
2. `fts5-only.json`;
3. `exact-fts5.json`;
4. `graph-expansion.json`;
5. `graph-temporal.json`;
6. `graph-temporal-contradiction.json`; and
7. `rule-reasoning.json`.

`snapshot-exact` uses authored source identities and is an oracle-style storage upper bound. It is
not evidence that query text can resolve those identities. The remaining treatments add lexical,
graph, temporal, contradiction, and fixed rule-reasoning behavior in a declared order.

## Authenticate the bundle

```bash
uv run praxisledger evaluate verify-suite \
  --corpus fixtures/evaluation/corpus-v1.json \
  --profile config/evaluation/runtime-profile-v1.json \
  --suite "$OUTPUT_DIRECTORY/suite.json"
```

Verification recomputes the semantic corpus identity, checks its physical byte digest, authenticates
the runtime profile, suite fingerprint, every report byte digest and report fingerprint, metrics,
deltas, commands, and per-case runtime identities. Moving an intact bundle does not change its
identity. Editing a report, suite field, or referenced profile makes verification fail closed.

## Read the evidence before choosing policy

The suite reports raw outcomes and realized failure labels. Review at least:

- precision and recall for every treatment, not only the final treatment;
- citation integrity and unsupported-claim rate for rule reasoning;
- temporal, contradiction, and abstention correctness where applicable;
- every null metric and why it is unavailable;
- current-minus-previous deltas with their declared higher- or lower-is-better direction; and
- p50 and p95 latency as host-specific advisory evidence.

Initial suites intentionally omit calibration. Confidence remains a policy score; Brier score,
reliability bins, and confidence-accuracy gap stay null until independently labeled calibration is
accepted.

The source-foundation package itself checked in no report bundle or numeric policy. The first exact
baseline is now retained under
[`release/alpha/evaluation/0aa6906c565f19214bd69230635a6f4f8588a952/`](../../release/alpha/evaluation/0aa6906c565f19214bd69230635a6f4f8588a952/README.md).
It names the published foundation commit, preserves the generated report bytes, and remains
machine-authenticatable after relocation. Raw weak results are evidence to review, not values to
hide or tune away.

## First baseline outcome

The first v1 run preserved evidence recall at `1.0` and citation integrity at `1.0` for every
treatment. FTS5-only precision improved by `0.125` over the snapshot-exact upper bound. Later
stages also exposed regressions: exact plus FTS5 and graph expansion each lost `0.125` precision,
the combined contradiction stage lost the temporal gain from the preceding stage, and final rule
reasoning lost the preceding contradiction and abstention gains.

Final rule reasoning reported precision `0.8125`, recall `1.0`, citation integrity `1.0`,
unsupported-claim rate `1.0`, and zero temporal, contradiction, abstention, exact-match, and
normalized-match correctness. Calibration fields remain null. Those results do not justify Alpha
promotion. The checked-in evidence README records the complete table, environment, digests, and
exact commands. Current v2 source structurally assesses replay-authenticated claims and outcomes,
but only an exact suite generated from its published commit can support a new gate decision.

## Apply an approved policy

After the owner approves a corpus-bound `evaluation_gate_policy/v2`, apply it to the already
authenticated v2 suite:

```bash
uv run praxisledger evaluate gate \
  --corpus fixtures/evaluation/corpus-v1.json \
  --profile config/evaluation/runtime-profile-v1.json \
  --suite "$OUTPUT_DIRECTORY/suite.json" \
  --policy config/evaluation/alpha-gate-policy-v2.json \
  --output "$OUTPUT_DIRECTORY/gate-result.json"
```

The policy path above belongs to the later threshold/evidence package and is not present in the
foundation. A failed required check returns exit code 6 and still emits the authenticated gate
result. Advisory failures remain visible without changing the result status. Null or missing
required evidence fails; latency is advisory unless the approved policy explicitly makes it
binding.
