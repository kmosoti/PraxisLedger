# PL-07b Alpha gate evidence

This directory preserves the authenticated seven-treatment v2 run from the published PL-07b
runtime correction and its passing Alpha gate decision. The report and suite bytes are unchanged
from the source-bound run. The policy and gate result were added only after that source revision
was published and independently verified.

## Identity

- Source revision: `896cad06f1665d64f77d9bad99bb961acf049909`
- Suite ID: `alpha-runtime-v2`
- Suite fingerprint:
  `sha256:275af06675f49e2d9d9bd98345e45910db47414411ead0a51e88ef4d1d9f4f2c`
- Suite file SHA-256: `d653ee4fe62fb8e6af94cee25bbd724047270a6768e600656de66c99b1202093`
- Policy ID: `alpha-runtime-gate-policy-v2`
- Policy fingerprint:
  `sha256:a4054cbbcd1e9a9305bb31a370d67ec490210bf40b013e755141eb31640c0c9d`
- Policy file SHA-256: `d5d5e4442a54e035889135b422e411f88dfc48c47487d200c47aa1de7481dadd`
- Gate status: `passed`
- Gate-result fingerprint:
  `sha256:c1feccef4219a3b0d76239b9564c99cba6a2c7fc820999326bc8e317360e66b5`
- Gate-result file SHA-256:
  `de8878444bfb95c3f853f9f67b5edb133c627ae7e09af1bb39b58bc3a7571c28`
- Corpus ID: `praxisledger-alpha-v1`
- Semantic corpus digest:
  `sha256:d9bff3f32fdd8ad9a714e32412098cbea126c59edac5e30292c4a22cbbbc7886`
- Physical corpus digest:
  `sha256:fbb2027e89d8d64577931253186f1839349162b0c3476fd69c64f5c704977d13`
- Runtime profile fingerprint:
  `sha256:581d18c1b6c8f34c4c2fd5996077d780ba41f925e28536ddf612b5b54c8ee14f`
- Environment: Python 3.14.6, SQLite 3.53.1, schema version 6, Linux x86-64 under WSL2

The report files retain these SHA-256 byte digests:

| File | SHA-256 |
| --- | --- |
| `snapshot-exact.json` | `5c44ac8d8a06cec21af06d9a25647077efa106d5bb9bb936365ea1dd88aef678` |
| `fts5-only.json` | `5bb12a028ac2cd1487c1c2e978ec76a0755b582a971d93c4942c6eeafade455d` |
| `exact-fts5.json` | `9700f86e5bc87f98346dad58d4a89e2e4d57774a3e41273a1a23754646d23efb` |
| `graph-expansion.json` | `d55d9fe92b9b5ff687da2026492b7fd52ec305bc6b061db17bd47c9ed04d84b8` |
| `graph-temporal.json` | `549ad974439f148365e747cab764ec650f150f151e0400bcdd98ee60d5da8fd0` |
| `graph-temporal-contradiction.json` | `fff6228c70dff1dc57ece7439bc82f514aee7d0cdb7e6ffad0152c20c7f7817b` |
| `rule-reasoning.json` | `0214ec7123315c0840220ee159b95d8db59f2cbe19968a2d1bef4c6e2fcd0aad` |

## Approved policy

The owner-approved policy follows the charter's precision-first release boundary. Rule reasoning
must meet all seven checks:

| Metric | Comparator | Threshold | Observed |
| --- | --- | ---: | ---: |
| Evidence precision at k | minimum | 0.8 | 0.8125 |
| Evidence recall at k | minimum | 1.0 | 1.0 |
| Citation integrity | minimum | 1.0 | 1.0 |
| Unsupported-claim rate | maximum | 0.0 | 0.0 |
| Temporal correctness | minimum | 1.0 | 1.0 |
| Contradiction correctness | minimum | 1.0 | 1.0 |
| Abstention correctness | minimum | 1.0 | 1.0 |

The precision threshold leaves only a small margin below the measured result instead of fitting
the policy to exact equality. Recall and every structural answer-quality check bind at their ideal
value; unsupported claims bind at zero. Latency is authenticated but advisory because it varies by
host. Exact and normalized wording scores are diagnostics rather than evidence-support judgments.
Calibration fields remain unavailable, so this package makes no calibrated-probability claim.

No prior-treatment regression rule is part of the Alpha decision. The ordered intermediate
treatments remain visible in full so future policy changes cannot hide their gains or regressions;
the release gate binds the final product boundary exercised by `Ledger.reason`.

## Metrics

`null` means the metric is unavailable for that treatment. Latency records the source host and
is not expected to reproduce numerically on another host.

| Treatment | Precision@10 | Recall@10 | Unsupported | Temporal | Contradiction | Abstention | Citation | Exact | Normalized | p50 ms | p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| snapshot-exact | 0.8125 | 1.0 | null | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 0.926709 | 1.74227725 |
| fts5-only | 0.9375 | 1.0 | null | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 1.832768 | 2.09975065 |
| exact-fts5 | 0.8125 | 1.0 | null | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 2.2191215 | 3.0434953 |
| graph-expansion | 0.6875 | 1.0 | null | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 4.1018405 | 5.8386979 |
| graph-temporal | 0.6875 | 1.0 | null | 0.5 | 0.0 | 0.25 | 1.0 | 0.0 | 0.0 | 4.540001 | 7.396656 |
| graph-temporal-contradiction | 0.6875 | 1.0 | null | 0.0 | 0.5 | 0.25 | 1.0 | 0.0 | 0.0 | 3.8784005 | 5.64828 |
| rule-reasoning | 0.8125 | 1.0 | 0.0 | 1.0 | 1.0 | 1.0 | 1.0 | 0.0 | 0.0 | 16.858451 | 19.50293135 |

The final v2 treatment preserves full evidence recall and citation integrity while structurally
passing temporal, contradiction, abstention, and unsupported-claim checks. Exact and normalized
matches remain zero because the product emits replayable structured claims rather than imitating
the reviewed gold sentences. Brier score, reliability bins, and confidence-accuracy gap remain
unavailable because the corpus has no independently labeled calibration evidence.

## Exact commands

The suite records its original source-bound generation command:

```bash
uv run praxisledger evaluate run-suite \
  --corpus fixtures/evaluation/corpus-v1.json \
  --profile config/evaluation/runtime-profile-v1.json \
  --source-revision 896cad06f1665d64f77d9bad99bb961acf049909 \
  --output-directory .praxisledger/source-v2-896cad06f1665d64f77d9bad99bb961acf049909
```

Authenticate the relocated bundle:

```bash
uv run praxisledger evaluate verify-suite \
  --corpus fixtures/evaluation/corpus-v1.json \
  --profile config/evaluation/runtime-profile-v1.json \
  --suite release/alpha/evaluation/896cad06f1665d64f77d9bad99bb961acf049909/suite.json
```

Recompute the gate into a fresh path and compare it with the retained decision:

```bash
GATE_DIRECTORY="$(mktemp -d)"
uv run praxisledger evaluate gate \
  --corpus fixtures/evaluation/corpus-v1.json \
  --profile config/evaluation/runtime-profile-v1.json \
  --suite release/alpha/evaluation/896cad06f1665d64f77d9bad99bb961acf049909/suite.json \
  --policy config/evaluation/alpha-gate-policy-v2.json \
  --output "$GATE_DIRECTORY/gate-result.json"
cmp \
  "$GATE_DIRECTORY/gate-result.json" \
  release/alpha/evaluation/896cad06f1665d64f77d9bad99bb961acf049909/gate-result.json
```

CI runs the same authentication and comparison before the full test gate.
