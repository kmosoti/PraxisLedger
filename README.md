# PraxisLedger

PraxisLedger is a local-first evidence ledger for building temporal capability graphs and
answering questions without losing the observations that support an answer.

> **Status: MVP with the PL-06 Alpha reasoning slice implemented.** The embedded Python SDK and
> deterministic CLI provide a hardened SQLite ledger, immutable filesystem artifact storage,
> transactional artifact/event ingestion, exact and FTS5 retrieval, revision-bound Markdown, and
> explicit temporal graph projection, bounded historical traversal, fixed rule-planned reasoning,
> cited answers or abstention, immutable replay capsules, and Markdown/OKF v0.1 answer projection.
> The Alpha evaluation gate, vectors, daemon transports, and integrations are not implemented yet.

## Why this exists

Work evidence is usually scattered across logs, documents, incidents, benchmarks, and execution
artifacts. Search can recover fragments, but it does not reliably distinguish an immutable
observation from a revisable claim or explain what was true at a particular time.

PraxisLedger keeps those concerns separate:

1. raw artifacts and evidence events preserve what was observed;
2. entities, temporal edges, and claims form a derived graph;
3. retrieval selects evidence before reasoning;
4. every answer cites evidence or explicitly abstains; and
5. Markdown and OKF-compatible documents are projections, never the canonical ledger.

The authoritative product boundary is an embedded Python SDK plus a deterministic CLI. A local
daemon, HTTP/MCP transports, vector retrieval, Rust accelerators, and cross-repository adapters are
later delivery choices, not bootstrap dependencies.

## Run the end-to-end path

Prerequisites: Python 3.14 and [uv](https://docs.astral.sh/uv/).

The checked-in fixtures need no credentials or network access:

```bash
uv sync --locked --all-groups

APP_DIR="$(mktemp -d)/praxisledger"
uv run praxisledger ingest artifact \
  --application-directory "$APP_DIR" \
  --document fixtures/ingestion/artifact-v1.json \
  --content fixtures/ingestion/artifact-v1.txt
uv run praxisledger ingest event \
  --application-directory "$APP_DIR" \
  --document fixtures/ingestion/evidence-event-v1.json

INDEX_RESULT="$(uv run praxisledger index rebuild --application-directory "$APP_DIR")"
printf '%s\n' "$INDEX_RESULT"
uv run praxisledger retrieve \
  --application-directory "$APP_DIR" \
  --request fixtures/retrieval/lexical-request-v1.json

LEDGER_REVISION="$(printf '%s' "$INDEX_RESULT" | \
  uv run python -c 'import json,sys; print(json.load(sys.stdin)["ledger_revision"])')"
uv run praxisledger project markdown \
  --application-directory "$APP_DIR" \
  --ledger-revision "$LEDGER_REVISION" \
  --output "$APP_DIR/evidence.md"
```

Commands emit one compact, versioned JSON object by default. The retrieval result includes stable
source references, stage provenance, named scores, and a content-derived fingerprint. For example,
the fixture phrase resolves to the observation that contains it:

```json
{"source":{"event_id":"evt_ingestion_fixture","id":"obs_second_lexically","kind":"observation"},"source_ref":"observation:evt_ingestion_fixture:obs_second_lexically#chunk=0","stages":["lexical"]}
```

That abbreviated example shows the important fields, not the full result envelope. Use explicit
text output when desired:

```bash
uv run praxisledger status --format text
uv run praxisledger retrieve \
  --application-directory "$APP_DIR" \
  --request fixtures/retrieval/exact-request-v1.json \
  --format text
```

Inspect all bundled public schemas with `uv run praxisledger schemas list`, or print one with
`uv run praxisledger schemas show retrieval_request`.

## Run the temporal graph fixture

The graph fixture uses ordinary immutable evidence events whose structured attributes contain only
explicit policy-selected graph operations. Load its events through the SDK, rebuild the complete
derived graph, then traverse the exact checked-in fingerprint:

```bash
GRAPH_DIR="$(mktemp -d)/praxisledger-graph"
uv run python - "$GRAPH_DIR" <<'PY'
import json
import sys
from pathlib import Path

from praxisledger import Ledger

fixture = json.loads(Path("fixtures/graph/canonical-events-v1.json").read_text())
with Ledger.open(sys.argv[1]) as ledger:
    for event in fixture["events"]:
        ledger.ingest_event(event)
PY

uv run praxisledger graph rebuild \
  --application-directory "$GRAPH_DIR" \
  --policy fixtures/graph/projection-policy-v1.json
uv run praxisledger graph traverse \
  --application-directory "$GRAPH_DIR" \
  --request fixtures/graph/current-request-v1.json
```

The current result resolves Alpha and Beta, exposes the active replacement edge and superseded
original edge, retains all three mode claims, and records the explicit modern-versus-hybrid
contradiction with evidence. The historical request in `fixtures/graph/historical-request-v1.json`
resolves the earlier two-hop Alpha-to-Beta-to-Gamma path. Any canonical append makes the graph
stale until an explicit rebuild; traversal never silently serves the older snapshot.

Run the reviewed historical fact request and project its stored execution:

```bash
REASON_RESULT="$(uv run praxisledger reason \
  --application-directory "$GRAPH_DIR" \
  --request fixtures/reasoning/fact-request-v1.json)"
printf '%s\n' "$REASON_RESULT"

EXECUTION_ID="$(printf '%s' "$REASON_RESULT" | \
  uv run python -c 'import json,sys; print(json.load(sys.stdin)["execution_id"])')"
uv run praxisledger reason \
  --application-directory "$GRAPH_DIR" \
  --replay "$EXECUTION_ID"
uv run praxisledger project reasoning \
  --application-directory "$GRAPH_DIR" \
  --execution-id "$EXECUTION_ID" \
  --ledger-revision sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df \
  --kind okf_v0.1 \
  --output "$GRAPH_DIR/answer-okf.md"
```

The query prose remains human intent. Exact selectors or literal lexical clauses are separate
operands, and the query class selects a built-in operator order. Only explicit structured claims
can produce `answered`; missing evidence produces `no_evidence`, while unsupported,
low-confidence, or contradictory support produces `abstained`. Replay uses the immutable stored
capsule and therefore does not require a historical graph or lexical index.

## Architecture

```mermaid
flowchart LR
    n_evidence["Evidence inputs"] --> n_ledger["Canonical evidence ledger"]
    n_ledger --> n_temporal["Temporal graph"]
    n_ledger --> n_retrieval["Precision-first retrieval"]
    n_temporal --> n_retrieval
    n_retrieval --> n_answer["Cited answer or explicit abstention"]
    n_answer --> n_output["Markdown / OKF projection"]
```

The runtime uses SQLite and built-in FTS5 with a filesystem content-addressed store. Canonical
evidence defines the ledger revision; the lexical index, Markdown, and temporal graph are
reproducible projections. Reasoning executions are derived immutable capsules excluded from that
revision. Claims remain derived, confidence-bearing, temporal, revisable, and linked to evidence.
See [architecture](docs/architecture.md), the [reasoning runtime](docs/specs/reasoning-runtime.md), the
[temporal graph specification](docs/specs/temporal-graph.md), and the
[decision records](docs/decisions/README.md).

## Repository map

- [`schemas/`](schemas/) — canonical JSON Schema 2020-12 contracts
- [`fixtures/contracts/`](fixtures/contracts/) — valid and invalid contract examples
- [`fixtures/graph/`](fixtures/graph/) — replayable temporal graph and traversal examples
- [`fixtures/reasoning/`](fixtures/reasoning/) — all query classes and exact answer projections
- [`src/praxisledger/`](src/praxisledger/) — installable SDK, storage adapters, and CLI
- [`tests/`](tests/) — unit and contract checks
- [`docs/`](docs/) — charter, thesis, architecture, specifications, security, and evaluation
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — local workflow and acceptance gates

The project deliberately does not contain empty service, Rust, integration, or release
trees. Those paths should appear only when a milestone owns working behavior in them.

## Development gate

Run focused checks first:

```bash
uv build
uv run praxisledger status
uv run pytest tests/unit tests/contract -q
uv run ruff format --check .
uv run ruff check .
uv run ty check
```

Then run the maintained full test gate:

```bash
uv run pytest --cov=praxisledger --cov-report=term-missing -q
```

The coverage threshold is enforced in `pyproject.toml`.

## Roadmap

The ordered capability milestones are:

1. **Bootstrap** — contracts, decisions, installable package, fixtures, and CI.
2. **MVP** — SQLite ledger, content-addressed artifacts, ingest, exact lookup, FTS5 retrieval, and
   Markdown projection.
3. **Alpha** — temporal graph traversal and rule-planned cited answers are implemented; the
   gold-query evaluation exit gate remains.
4. **Beta and later** — compression experiments, calibration, integrations, optional daemon
   transports, and only then evidence-backed acceleration work.

See the [roadmap](docs/roadmap.md) for entry and exit criteria.

## License

No license has been selected yet. Until the owner adds one, normal copyright restrictions apply.
