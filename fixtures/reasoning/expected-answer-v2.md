# PraxisLedger Reasoning Projection

- Ledger revision: `sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df`
- Execution: `exec_a775ce55a3408beca1b60db520f08488`
- Result fingerprint: `sha256:175f7a0aecf064fee1ed03275cdeb1c921368ee29d27e32bcfdcaa68ed370976`
- Query: `qry_fact_historical`
- Query class: `fact_recovery`
- Plan: `plan_fact_recovery_v2` / `sha256:2f5fec263bb60027c459f01dee92fa88941fb540ff45311016b8fdaf934a5908`
- Policy: `reason_policy_default_v2` / `sha256:7c0bed44b709a3923b45da1506dc1d7c1b6e700a7d41ea51012b1b02d79f127e`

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
