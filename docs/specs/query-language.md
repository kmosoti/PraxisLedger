# Query language

Contract v1 is a structured query envelope, not free-form SQL and not an executable plan.

## Required fields

- `schema_version`: `praxisledger.query/v1`
- `query_id`: caller-supplied stable identifier
- `query_text`: human or agent question
- `query_class`: one of `fact_recovery`, `temporal_state`,
  `contradiction_supersession`, or `capability_synthesis`
- `retrieval`: allowed modes and result limit

Optional `as_of` and `entity_ids` narrow the evidence set. `minimum_confidence` is an answer-policy
input, not a promise that stored confidence is calibrated.

## Modes

Required v1 modes are:

- `exact` — stable ID and typed-filter lookup;
- `lexical` — FTS5 terms and phrases;
- `graph` — bounded expansion from resolved entity anchors; and
- `temporal` — validity, supersession, and contradiction folding.

The order supplied by the caller does not authorize arbitrary execution order. The deterministic
planner chooses from supported operator chains for the query class. `vector` is deliberately not a
v1 required mode.

## Failure behavior

Malformed envelopes fail validation. Unsupported query classes or modes are contract errors.
Syntactically valid queries with no evidence produce a `no_evidence` answer. Insufficient or
conflicting support produces `abstained`; it must not be converted into an uncited answer.

No query field contains SQL, filesystem commands, model prompts, or executable code.

## Execution wrapper

`praxisledger.reason_request/v1` binds one unchanged query envelope to an exact lowercase SHA-256
ledger revision. If the query declares `exact` or `lexical`, the wrapper must also carry an explicit
`praxisledger.retrieval_request/v1` whose revision and limit match the query. Exact selectors and
literal terms or phrases are therefore executable operands; `query_text` remains human intent and
is never converted into FTS syntax.

Graph or temporal modes require `as_of` and at least one entity anchor. The reason runtime obtains
the exact current graph fingerprint and constructs its own bounded traversal request. Query class,
mode, retrieval operands, graph requirements, and fixed operator presence are cross-validated
before execution. Callers cannot submit a policy, plan, SQL, raw FTS expression, or operator list.

The built-in v1 plans are inspection-only in `praxisledger.reason_policy/v1`; they are not an
extension point. `capability_synthesis` may compile multiple compatible structured claims. The
other classes require exactly one supported proposition after temporal and contradiction folding.
