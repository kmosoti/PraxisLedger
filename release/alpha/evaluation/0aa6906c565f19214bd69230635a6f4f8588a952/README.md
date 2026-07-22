# PL-07b first runtime baseline

This directory preserves the first authenticated seven-treatment run from the published PL-07b
evaluation foundation. It is baseline evidence, not a passing Alpha gate result.

## Identity

- Source revision: `0aa6906c565f19214bd69230635a6f4f8588a952`
- Suite ID: `alpha-runtime-v1`
- Suite fingerprint: `sha256:21fd7d7466cc107df3fda9d76baa41a7d94d6cab4879a16fd855259c2522314b`
- Suite file SHA-256: `1a61cb34855a806f587362637b0e0494848d6012937acdb11fdb53e721e619e7`
- Corpus ID: `praxisledger-alpha-v1`
- Semantic corpus digest: `sha256:d9bff3f32fdd8ad9a714e32412098cbea126c59edac5e30292c4a22cbbbc7886`
- Physical corpus digest: `sha256:fbb2027e89d8d64577931253186f1839349162b0c3476fd69c64f5c704977d13`
- Runtime profile fingerprint: `sha256:581d18c1b6c8f34c4c2fd5996077d780ba41f925e28536ddf612b5b54c8ee14f`
- Environment: Python 3.14.6, SQLite 3.53.1, schema version 6, Linux x86-64 under WSL2

The report files retain these SHA-256 byte digests:

| File | SHA-256 |
| --- | --- |
| `snapshot-exact.json` | `d287057f8ace967e542bb874e3c6638e2144c8c705e70450a41f60d513fa02cf` |
| `fts5-only.json` | `2692e3a6ab95043a5572315399b226855e7ebfaf6940b5e1e61570de44824eda` |
| `exact-fts5.json` | `56d9bfc707117a22f144ea89720bf4c2e5e598ef1c47d167f71656d70f408b05` |
| `graph-expansion.json` | `4ba1cbf3473832006249094bf8a628083f2259badfe9f7a8b4bceec6e1a7a912` |
| `graph-temporal.json` | `33886a1e7d16940c5b15f835bcff0272107eb39b2b21e0532e6ac0a9dab9e943` |
| `graph-temporal-contradiction.json` | `4ed6efbe341038a0e8d2fbb7b6ae6edb1797be66fdc806afa6860ae4eede318b` |
| `rule-reasoning.json` | `eb3a3faa78090fbc4d817710ccc6bbdd1ae0a17c4df47288472997c8a16692b2` |

## Exact commands

The suite records its original generation command with the ignored fresh output directory:

```bash
uv run praxisledger evaluate run-suite \
  --corpus fixtures/evaluation/corpus-v1.json \
  --profile config/evaluation/runtime-profile-v1.json \
  --source-revision 0aa6906c565f19214bd69230635a6f4f8588a952 \
  --output-directory .praxisledger/runtime-baseline-0aa6906c565f19214bd69230635a6f4f8588a952
```

The relocated checked-in bundle authenticates with:

```bash
uv run praxisledger evaluate verify-suite \
  --corpus fixtures/evaluation/corpus-v1.json \
  --profile config/evaluation/runtime-profile-v1.json \
  --suite release/alpha/evaluation/0aa6906c565f19214bd69230635a6f4f8588a952/suite.json
```

## Metrics

`null` means the metric is not available for that treatment. Latency records this host and is
advisory; it is authenticated but is not expected to reproduce numerically on another host.

| Treatment | Precision@10 | Recall@10 | Unsupported | Temporal | Contradiction | Abstention | Citation | Exact | Normalized | p50 ms | p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| snapshot-exact | 0.8125 | 1.0 | null | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 0.9379 | 1.275585 |
| fts5-only | 0.9375 | 1.0 | null | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 1.4636 | 2.02470065 |
| exact-fts5 | 0.8125 | 1.0 | null | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 1.8844 | 2.81777 |
| graph-expansion | 0.6875 | 1.0 | null | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 3.55325 | 5.0046 |
| graph-temporal | 0.6875 | 1.0 | null | 0.5 | 0.0 | 0.25 | 1.0 | 0.0 | 0.0 | 3.4897 | 5.00559565 |
| graph-temporal-contradiction | 0.6875 | 1.0 | null | 0.0 | 0.5 | 0.25 | 1.0 | 0.0 | 0.0 | 3.57535 | 4.93338935 |
| rule-reasoning | 0.8125 | 1.0 | 1.0 | 0.0 | 0.0 | 0.0 | 1.0 | 0.0 | 0.0 | 15.76115 | 17.56133935 |

FTS5-only gained `0.125` precision over snapshot-exact. Exact plus FTS5 then lost `0.125`, and
graph expansion lost another `0.125`. Temporal filtering gained `0.5` temporal correctness and
`0.25` abstention correctness. The contradiction stage gained `0.5` contradiction correctness but
lost the preceding `0.5` temporal gain. Final reasoning recovered `0.125` precision while losing
`0.5` contradiction and `0.25` abstention correctness; its unsupported-claim rate is `1.0`.

Brier score, reliability bins, and confidence-accuracy gap remain unavailable because the reviewed
corpus does not yet contain independently labeled calibration evidence.

## Gate status

No numeric policy or gate result belongs to this baseline package. Project status remains MVP. An
owner-approved policy must be authored and applied separately; a failed policy must lead to a
bounded runtime-quality successor rather than weaker corpus expectations or fitted thresholds.
