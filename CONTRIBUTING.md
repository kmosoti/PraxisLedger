# Contributing to PraxisLedger

PraxisLedger is in its Bootstrap milestone. Changes should make the evidence and contract
boundaries more explicit without pretending later runtime capabilities exist.

## Local setup

```bash
uv sync --locked --all-groups
uv run praxisledger status
```

Python 3.14 is required. Runtime package code uses only the standard library during Bootstrap;
development dependencies provide formatting, typing, schema validation, testing, and packaging.

## Change discipline

1. Read the relevant decision records and specifications.
2. State which public contract or internal behavior changes.
3. Add or update black-box tests.
4. For a schema change, update its version policy when compatibility changes and add both a valid
   fixture and an invalid boundary fixture.
5. Run focused checks, then the full gate documented below.
6. Inspect the final diff and keep unrelated files out of the change.

Architecture changes require a new or superseding ADR. Do not silently revise an accepted ADR to
make history look linear.

## Documentation visuals

Use Mermaid when a diagram materially clarifies direction, sequence, state, hierarchy, or data
relationships. Choose the matching diagram type and keep each diagram focused on one concept.
Prefer concise prose or a table for simpler facts, and do not turn commands, output samples, or
code into diagrams. Diagram types are examples rather than an allowlist.

Keep parser identifiers neutral and prefixed, such as `n_source`, and put human wording in quoted
labels. Do not use Mermaid grammar words such as `graph` as bare identifiers. Validate the exact
block with a Mermaid version compatible with its GitHub target before submission.

## Verification

```bash
uv build
uv run praxisledger status
uv run pytest tests/unit tests/contract -q
uv run ruff format --check .
uv run ruff check .
uv run ty check
uv run pytest --cov=praxisledger --cov-report=term-missing -q
```

## Commits and delivery

Keep commits bounded to one concern. Do not commit generated environments, local ledger data, build
artifacts, or coverage state. Publishing packages, tags, releases, and remote project metadata
requires explicit owner authorization.
