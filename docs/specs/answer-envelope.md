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

`derived_claim_ids` names claims materialized by or selected for the answer. These claims remain
derived projections and cannot replace their citations.

## Replay

The future runtime must record the query envelope, ledger revision, selected evidence set, planner
and policy version, answer envelope, and any model execution context. Context compression may
produce a working view but cannot discard the pre-compression evidence set.

## Rendering

JSON is the canonical machine envelope. Human text, HTML, Markdown, and OKF-compatible documents are
renderings of the same envelope and must preserve citation and abstention semantics.
