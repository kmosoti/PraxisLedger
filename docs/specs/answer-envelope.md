# Answer envelope

An answer compiles selected evidence into a reviewable outcome.

## Status

- `answered` means the text is supported by one or more exact citations.
- `abstained` means evidence exists but policy cannot support an answer.
- `no_evidence` means retrieval found no qualifying support.

An answered envelope requires at least one citation. An abstained or no-evidence envelope requires
an `abstention_reason`. Confidence is always in `[0, 1]`; until calibrated evaluation exists, it is
a policy score and must not be described as an empirical probability.

## Citations

Every citation identifies an evidence event and inline observation. An artifact digest may be added
when the cited observation is backed by raw content. Citation IDs must resolve against the exact
ledger revision used for answer compilation.

`derived_claim_ids` names the explicit structured graph claims selected for the answer. PL-06 does
not infer or materialize a new claim from prose. Selected claims remain derived projections and
cannot replace their citations.

## Replay

The runtime records the reason request, ledger revision, exact planner and policy identity,
retrieval and traversal results, ordered selected evidence, source claims, active conflicts,
lifecycle deltas, pre/post context fingerprints, answer, and a self-excluding result fingerprint.
The v1 context policy is identity: pre- and post-compression records authenticate the same evidence
set. `model_execution` is `null`. SQLite stores the complete bounded capsule as immutable derived
state, and replay revalidates its nested operator-result contracts, identities, fingerprints, and
selection links before reproducing answer compilation.

## Rendering

JSON is the canonical machine envelope. The implemented human renderings are deterministic
Markdown and a single OKF v0.1-compatible concept Markdown document. Both preserve status,
confidence semantics, structured claims, citations, abstention, ledger revision, plan/policy
identity, and execution fingerprint. A multi-file OKF bundle and HTML are not implemented.
