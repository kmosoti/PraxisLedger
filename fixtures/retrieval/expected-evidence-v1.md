# PraxisLedger Evidence Projection

Ledger revision: `sha256:d0e4785f10b17ab0535fa8ddab61eab08dc9d54c23a4e6fad12d3622982c1956`

This document is a deterministic projection. The local ledger remains authoritative.

## Artifacts

### `sha256:3373229b218ac43dd6e36680fff001a7410543a578be816b9b6fb67a8052c882`

- Citation: `artifact:sha256:3373229b218ac43dd6e36680fff001a7410543a578be816b9b6fb67a8052c882`
- Media type: `text/plain`
- Original bytes: 32
- Created at: `2026-07-21T14:00:00Z`

## Evidence events

### `evt_ingestion_fixture`

- Citation: `event:evt_ingestion_fixture`
- Type: `document.ingested`
- Observed at: `2026-07-21T14:00:00-05:00`
- Recorded at: `2026-07-21T19:00:02Z`

Artifacts:

- `artifact:sha256:3373229b218ac43dd6e36680fff001a7410543a578be816b9b6fb67a8052c882`

Observations:

#### `obs_second_lexically`

- Citation: `observation:evt_ingestion_fixture:obs_second_lexically`
- Kind: `document.content`

Evidence text:

    The fixture preserves caller observation order.

#### `obs_first_lexically`

- Citation: `observation:evt_ingestion_fixture:obs_first_lexically`
- Kind: `ingestion.result`

Evidence text:

    The matching artifact is durably linked.
