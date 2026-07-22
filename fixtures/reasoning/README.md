# Reasoning fixtures

Ingest `../graph/canonical-events-v1.json` in order, rebuild the graph with
`../graph/projection-policy-v1.json`, and rebuild the lexical index before exercising all five
requests. The checked-in ledger revision is bound to those exact immutable events:

`sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df`

The requests cover an answered historical fact, a current temporal abstention where retrieval finds
only one endpoint of an active conflict, an explicit contradiction abstention, lexical capability
synthesis, and a `no_evidence` boundary. Query prose is never converted into executable retrieval
syntax; exact selectors and literal lexical phrases are declared separately in each
`retrieval_request`.

The `expected-answer-v1` pair preserves byte-exact replay of the frozen v1 capsule. The additive
`expected-answer-v2` pair is the exact projection produced by the current v2 policy for the same
`fact-request-v1.json` input. The OKF fixtures are v0.1 concept Markdown documents with YAML
frontmatter. They do not claim that PraxisLedger emits a multi-file knowledge bundle.
