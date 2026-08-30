> **Lifecycle: Frozen — 2026-08-29.** This repository is preserved as an engineering snapshot. It is no longer a current focus and is not receiving feature development.

# PraxisLedger

PraxisLedger is a local-first evidence ledger for building temporal capability graphs and
answering questions without losing the observations that support an answer.

> **Status: Bootstrap.** The repository currently ships versioned contracts, an installable Python
> package, and contract-inspection commands. SQLite storage, artifact ingestion, retrieval,
> reasoning, and projections are roadmap work and are not implemented yet.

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

## Try the current surface

Prerequisites: Python 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --locked --all-groups
uv run praxisledger status
uv run praxisledger schemas list
uv run praxisledger schemas show evidence_event
```

`status` is JSON-first and intentionally reports the missing runtime capabilities:

```json
{"implemented":["contract-inspection","versioned-contracts"],"milestone":"bootstrap","planned":["artifact-ingestion","sqlite-ledger","lexical-retrieval","temporal-graph","evidence-bound-reasoning","markdown-okf-projections"],"project":"PraxisLedger","schema_version":"praxisledger.project-status/v1","version":"0.1.0.dev0"}
```

For a human-readable status:

```bash
uv run praxisledger status --format text
```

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

The first runtime milestone will use SQLite and FTS5 with a filesystem content-addressed store.
Claims remain derived, confidence-bearing, temporal, and linked to evidence. See
[architecture](docs/architecture.md) and the [decision records](docs/decisions/README.md).

## Repository map

- [`schemas/`](schemas/) — canonical JSON Schema 2020-12 contracts
- [`fixtures/contracts/`](fixtures/contracts/) — valid and invalid contract examples
- [`src/praxisledger/`](src/praxisledger/) — installable bootstrap package and CLI
- [`tests/`](tests/) — unit and contract checks
- [`docs/`](docs/) — charter, thesis, architecture, specifications, security, and evaluation
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — local workflow and acceptance gates

The project deliberately does not contain empty service, Rust, adapter, projection, or release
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
