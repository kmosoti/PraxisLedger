# PraxisLedger

PraxisLedger is a local-first evidence ledger for building temporal capability graphs and
answering questions without losing the observations that support an answer.

> **Status: MVP.** The embedded Python SDK and deterministic CLI now provide a hardened SQLite
> ledger, immutable filesystem artifact storage, transactional artifact/event ingestion, exact and
> FTS5 retrieval, and a revision-bound Markdown evidence projection. Temporal graph traversal,
> reasoning, vectors, daemon transports, and integrations are not implemented yet.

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

The MVP uses SQLite and built-in FTS5 with a filesystem content-addressed store. Canonical evidence
defines the ledger revision; the lexical index and Markdown are reproducible projections. Claims
remain derived, confidence-bearing, temporal, and linked to evidence. See
[architecture](docs/architecture.md) and the [decision records](docs/decisions/README.md).

## Repository map

- [`schemas/`](schemas/) — canonical JSON Schema 2020-12 contracts
- [`fixtures/contracts/`](fixtures/contracts/) — valid and invalid contract examples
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
3. **Alpha** — temporal graph traversal, rule-planned reasoning, cited answers, and a gold corpus.
4. **Beta and later** — compression experiments, calibration, integrations, optional daemon
   transports, and only then evidence-backed acceleration work.

See the [roadmap](docs/roadmap.md) for entry and exit criteria.

## License

No license has been selected yet. Until the owner adds one, normal copyright restrictions apply.
