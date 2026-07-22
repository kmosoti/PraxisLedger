---
type: "PraxisLedger Answer"
title: "Answer ans_c1d29df63f75d0d0fcc6ed08e7380fb6"
description: "answered answer for qry_fact_historical"
resource: "urn:praxisledger:answer:ans_c1d29df63f75d0d0fcc6ed08e7380fb6"
tags: ["praxisledger", "answer", "answered"]
timestamp: "2026-02-01T00:00:00Z"
okf_version: "0.1"
praxisledger_ledger_revision: "sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df"
praxisledger_execution_id: "exec_c1d29df63f75d0d0fcc6ed08e7380fb6"
praxisledger_result_fingerprint: "sha256:83693aa8d9a5d5b3c52f0f1f600213bad6998cce6543772a1420fb107e283bc3"
praxisledger_policy_score: 0.8
---

# Answer

Status: `answered`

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

- [observation:evt_graph_assertions:obs_claim_mode_old](praxisledger://evidence/evt_graph_assertions/obs_claim_mode_old)

## Replay

- Plan fingerprint: `sha256:f48b47d8d5d8a9ada59cbf5dd4e70d52b7e1396d8b79d48393d71db37e07354a`
- Policy fingerprint: `sha256:504dbc6e941b2a7bebc30c06623bd7d5fa1afec1681b3123bf7640b7dfa726cd`
- Pre-compression context: `sha256:6dcded26cbfa319589c80b01e773bd2cfee8ce3770a0b9f7608ab7d4858515c7`
- Post-compression context: `sha256:6dcded26cbfa319589c80b01e773bd2cfee8ce3770a0b9f7608ab7d4858515c7`
