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
