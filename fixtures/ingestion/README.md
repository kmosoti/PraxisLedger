# Ingestion fixtures

These files are a matching, executable PL-03 input set. `artifact-v1.txt` hashes to the digest in
`artifact-v1.json`; `evidence-event-v1.json` links that artifact and intentionally places its two
observations in reverse lexical ID order so reopen tests prove that caller array order is retained.

The general contract fixtures remain schema and cross-document examples. Their placeholder digest
does not name checked-in bytes, and their event references an entity that a fresh PL-03 ledger does
not synthesize.

The artifact must be ingested before the event. Repeating either identical input is idempotent.
