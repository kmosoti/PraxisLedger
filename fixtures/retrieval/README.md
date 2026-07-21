# Retrieval fixtures

These requests run against the checked-in ingestion fixture after its artifact and event are
ingested and the derived lexical index is rebuilt.

- `exact-request-v1.json` demonstrates stable event and composite observation identity.
- `lexical-request-v1.json` demonstrates a bounded literal phrase; it is not raw FTS syntax.
- `expected-evidence-v1.md` is the byte-exact Markdown projection for that canonical ledger state.

The index and Markdown files are projections. Deleting and rebuilding either does not alter the
canonical ledger revision.
