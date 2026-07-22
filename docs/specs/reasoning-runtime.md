# Reasoning runtime

PL-06 is a deterministic evidence-selection and structured-claim compilation boundary. It does not
perform free-form generation, infer claims from arbitrary observation prose, or execute a model.

## Public inputs and outputs

- `reason_policy/v2` exposes the current built-in planner, hard limits,
  structured-claim-only policy, identity compression, and disabled model adapter for inspection.
- `reason_request/v1` wraps one unchanged `query/v1`, an exact ledger revision, and any required
  explicit `retrieval_request/v1` operands.
- `reason_result/v2` returns either a typed error or a complete immutable successful execution
  capsule with a replay-derived answer basis.
- `reason_projection_result/v1` receipts exact new Markdown or OKF v0.1 projection bytes.

These contracts are additive. Stored reason-policy/result v1 capsules retain their exact v1
planner and compiler semantics. The meanings and validity of query, answer, claim, retrieval,
traversal, and evidence-projection v1 documents do not change.

## Fixed plans

Each new execution selects one ordered chain from `praxisledger.rule-planner/v2`. The declared
operators cover entity resolution, exact artifact/record lookup, lexical chunk retrieval, graph
expansion, time and lifecycle folding, contradiction folding, evidence aggregation, structured
claim selection, lifecycle deltas, answer compilation, and abstention as applicable. Some operators
are explicit no-ops when a mode is absent; their presence still makes plan identity stable.

Caller mode order is canonicalized. A caller cannot inject, reorder, or remove an operator. Query
prose is retained in the capsule but is not compiled into retrieval syntax or a plan. V2 executes
the declared graph/time chain for any dated entity-anchored request that can produce a structured
answer, even when exact or lexical modes omit an explicit graph token. V1 replay retains its
original mode-driven dispatch.

## Evidence and answer policy

Retrieval citations select exact immutable observations at or before `query.as_of`. They seed graph
claims that are active at that instant and whose subjects are in the bounded traversal. If an
explicit active conflict touches a seeded claim, both endpoints are retained, transitively, even
when only one endpoint intersects retrieval. This prevents retrieval filtering from silently
choosing one side. Lifecycle transitions and explicit active conflicts retain their own evidence
references.

The answer template renders only claim subject, predicate, and a scalar or entity object. It never
paraphrases observation bodies. Temporal answers prefix the canonical `query.as_of`. A resolved
supersession retains and renders the inactive prior claim plus its active replacement and cites
both supports. Outcomes are:

- `answered`: supported structured claims compile under the fixed class policy, all answer claim IDs
  name selected claims, all citations name selected observations, the minimum confidence is met,
  and there is no active unresolved conflict;
- `no_evidence`: no qualifying evidence was selected, with zero confidence and no citations; or
- `abstained`: evidence exists but has no supported structured claim, falls below the requested
  confidence, uses an unsupported object template, contains incompatible values, exceeds the query
  class compilation policy, contains an active contradiction, or has no claim valid at the
  requested instant.

Every v2 result records a closed outcome code, exact source-claim IDs, and any lifecycle resolution
used by compilation. Those fields are recomputed during replay; they are not caller or treatment
labels.

Confidence is the minimum selected claim policy score. It is not described as a calibrated
probability before the Alpha evaluation gate.

## Persistence and replay

SQLite migration v6 adds `reasoning_executions`. The canonical `ledger_revision` excludes this
derived table. Persistence authenticates the complete result, starts an immediate transaction,
rechecks the source revision and every selected observation/artifact reference, inserts exact
canonical JSON, reads it back, and commits last. Repeating the same execution is byte-idempotent;
reusing an execution identity for different bytes fails.

The capsule contains request, policy and planner versions, plan, retrieval and traversal outputs,
index/graph fingerprints, selected evidence, source claims, conflicts, lifecycle deltas, identity
pre/post context, answer, v2 answer basis, null model execution, and a deterministic result
fingerprint. Stored reads are bounded, duplicate-key-safe, UTF-8-only, metadata-checked, and
replay-authenticated. SQLite v6 stores both versions without a migration.

Replay does not query current canonical evidence, an old FTS index, or an old graph snapshot. It
validates the stored capsule, the nested retrieval/traversal contracts and self-fingerprints, their
request/revision/graph/time identities, and the outer fingerprints before rerunning pure answer
compilation over the recorded ordered context. A later canonical append therefore makes new
execution against the old revision invalid but does not invalidate replay or projection of the
stored execution.

## Projection

Markdown is a reviewable answer report. The OKF surface is one v0.1-compatible concept Markdown
file with non-empty `type` YAML frontmatter, standard Markdown content, and producer-specific
PraxisLedger replay metadata. Citation links use the local `praxisledger://evidence/...` identifier
scheme. This slice does not claim a navigable multi-file OKF bundle.

Both publishers require the capsule's exact ledger revision, refuse an existing path, reject
symlinked path traversal, write bounded UTF-8 through a private temporary file, and atomically link
the new target.
