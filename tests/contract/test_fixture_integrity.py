import json
from datetime import datetime
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).parents[2]
VALID = REPO_ROOT / "fixtures/contracts/valid"


def _load(name: str) -> dict[str, Any]:
    value: object = json.loads((VALID / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_valid_fixture_set_has_resolvable_references_and_ordered_time() -> None:
    artifact = _load("artifact.json")
    event = _load("evidence_event.json")
    entities = [_load("entity.json"), _load("entity_evidence_system.json")]
    edge = _load("graph_edge.json")
    claim = _load("claim.json")
    query = _load("query.json")
    answer = _load("answer.json")

    artifact_digests = {artifact["digest"]}
    observations_by_event = {
        event["event_id"]: {item["observation_id"] for item in event["observations"]}
    }
    entity_ids = {entity["entity_id"] for entity in entities}
    claim_ids = {claim["claim_id"]}

    assert set(event["artifact_digests"]) <= artifact_digests
    assert _instant(event["recorded_at"]) >= _instant(event["observed_at"])
    assert set(event["observations"][0]["entity_ids"]) <= entity_ids

    evidence_bearing = [*entities, edge, claim]
    for document in evidence_bearing:
        for reference in document["evidence_refs"]:
            assert reference["event_id"] in observations_by_event
            assert reference["observation_id"] in observations_by_event[reference["event_id"]]

    assert edge["source_entity_id"] in entity_ids
    assert edge["target_entity_id"] in entity_ids
    assert edge["valid_until"] is None
    assert claim["subject_entity_id"] in entity_ids
    assert claim["valid_until"] is None
    assert _instant(claim["derived_at"]) >= _instant(claim["valid_from"])

    assert answer["query_id"] == query["query_id"]
    assert set(answer["derived_claim_ids"]) <= claim_ids
    for citation in answer["citations"]:
        assert citation["event_id"] in observations_by_event
        assert citation["observation_id"] in observations_by_event[citation["event_id"]]
        assert citation["artifact_digest"] in artifact_digests
