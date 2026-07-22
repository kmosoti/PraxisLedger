# PraxisLedger Reasoning Projection

- Ledger revision: `sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df`
- Execution: `exec_c1d29df63f75d0d0fcc6ed08e7380fb6`
- Result fingerprint: `sha256:83693aa8d9a5d5b3c52f0f1f600213bad6998cce6543772a1420fb107e283bc3`
- Query: `qry_fact_historical`
- Query class: `fact_recovery`
- Plan: `plan_fact_recovery_v1` / `sha256:f48b47d8d5d8a9ada59cbf5dd4e70d52b7e1396d8b79d48393d71db37e07354a`
- Policy: `reason_policy_default_v1` / `sha256:504dbc6e941b2a7bebc30c06623bd7d5fa1afec1681b3123bf7640b7dfa726cd`

This file is a deterministic projection. The local evidence ledger remains authoritative.

## Outcome

- Status: `answered`
- Confidence: `0.8` (deterministic policy score)
- Compiled at: `2026-02-01T00:00:00Z`

Answer text:

    ent_alpha capability mode legacy.

## Structured claims

### `claim_alpha_mode_old`

    {
      "claim_id": "claim_alpha_mode_old",
      "confidence": 0.8,
      "derived_at": "2026-01-01T00:00:01Z",
      "evidence_refs": [
        {
          "event_id": "evt_graph_assertions",
          "observation_id": "obs_claim_mode_old"
        }
      ],
      "object": {
        "value": "legacy"
      },
      "predicate": "capability.mode",
      "schema_version": "praxisledger.claim/v1",
      "status": "accepted",
      "subject_entity_id": "ent_alpha",
      "supersedes_claim_ids": [],
      "valid_from": "2026-01-01T00:00:00Z",
      "valid_until": null
    }

## Citations

- `observation:evt_graph_assertions:obs_claim_mode_old`

## Replay context

- Selected evidence: 1
- Pre-compression: `sha256:6dcded26cbfa319589c80b01e773bd2cfee8ce3770a0b9f7608ab7d4858515c7`
- Post-compression: `sha256:6dcded26cbfa319589c80b01e773bd2cfee8ce3770a0b9f7608ab7d4858515c7`
- Compression: `identity`
- Model execution: `none`
