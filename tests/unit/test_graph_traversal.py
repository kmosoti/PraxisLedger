import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from praxisledger.graph_projection import (
    GraphResourceLimitError,
    GraphSnapshot,
    ProjectedEdge,
    build_graph_snapshot,
    default_projection_policy,
)
from praxisledger.graph_traversal import (
    TraversalRequest,
    TraversalValidationError,
    parse_traversal_request,
    traversal_failure_document,
    traverse_graph,
)
from praxisledger.ingestion import validate_event_document
from praxisledger.retrieval import EvidenceSnapshot

REPO_ROOT = Path(__file__).parents[2]
GRAPH_FIXTURES = REPO_ROOT / "fixtures/graph"
LEDGER_REVISION = "sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df"


def _load(name: str) -> dict[str, Any]:
    value: object = json.loads((GRAPH_FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _snapshot() -> GraphSnapshot:
    events = cast(list[dict[str, object]], _load("canonical-events-v1.json")["events"])
    evidence = EvidenceSnapshot(
        ledger_revision=LEDGER_REVISION,
        artifacts=(),
        events=tuple(validate_event_document(event) for event in events),
    )
    return build_graph_snapshot(evidence, default_projection_policy())


def _request(name: str = "current-request-v1.json", **updates: object) -> TraversalRequest:
    document = copy.deepcopy(_load(name))
    document.update(updates)
    return parse_traversal_request(document)


def test_parse_traversal_request_is_closed_bounded_and_canonical() -> None:
    request = _request(
        start_entity_ids=["ent_beta", "ent_alpha"],
        relation_types=["uses.service", "provides.capability"],
    )
    assert request.start_entity_ids == ("ent_alpha", "ent_beta")
    assert request.relation_types == ("provides.capability", "uses.service")
    assert request.as_dict()["schema_version"] == "praxisledger.traversal_request/v1"

    cases: list[tuple[str, dict[str, object]]] = []
    missing = _load("current-request-v1.json")
    del missing["direction"]
    cases.append(("fields are invalid", missing))
    wrong_version = _load("current-request-v1.json")
    wrong_version["schema_version"] = "praxisledger.traversal_request/v2"
    cases.append(("schema_version", wrong_version))
    bad_direction = _load("current-request-v1.json")
    bad_direction["direction"] = "sideways"
    cases.append(("direction", bad_direction))
    bool_depth = _load("current-request-v1.json")
    bool_depth["max_depth"] = True
    cases.append(("must be an integer", bool_depth))
    empty_start = _load("current-request-v1.json")
    empty_start["start_entity_ids"] = []
    cases.append(("between 1 and 32", empty_start))
    duplicate_start = _load("current-request-v1.json")
    duplicate_start["start_entity_ids"] = ["ent_alpha", "ent_alpha"]
    cases.append(("unique", duplicate_start))
    too_small = _load("current-request-v1.json")
    too_small["start_entity_ids"] = ["ent_alpha", "ent_beta"]
    too_small["max_entities"] = 1
    cases.append(("must cover", too_small))
    bad_boolean = _load("current-request-v1.json")
    bad_boolean["include_inactive"] = 1
    cases.append(("must be a boolean", bad_boolean))
    non_json = _load("current-request-v1.json")
    non_json["as_of"] = {"unsafe": {1, 2}}
    cases.append(("bounded canonical JSON", non_json))
    invalid_id = _load("current-request-v1.json")
    invalid_id["request_id"] = "unsafe"
    cases.append(("invalid value", invalid_id))
    invalid_relations = _load("current-request-v1.json")
    invalid_relations["relation_types"] = "uses.service"
    cases.append(("must be an array", invalid_relations))

    for message, document in cases:
        with pytest.raises(TraversalValidationError, match=message):
            parse_traversal_request(document)


def test_historical_and_current_traversal_fold_state_without_future_leakage() -> None:
    snapshot = _snapshot()
    historical = traverse_graph(snapshot, _request("historical-request-v1.json"))
    current = traverse_graph(snapshot, _request())

    assert [(item.entity.entity_id, item.depth) for item in historical.entities] == [
        ("ent_alpha", 0),
        ("ent_beta", 1),
        ("ent_gamma", 2),
    ]
    assert [item.edge.edge_id for item in historical.edges] == [
        "edge_alpha_uses_beta_old",
        "edge_beta_provides_gamma",
    ]
    assert [item.claim.claim_id for item in historical.claims] == ["claim_alpha_mode_old"]
    assert historical.conflicts == ()

    assert [(item.entity.entity_id, item.depth) for item in current.entities] == [
        ("ent_alpha", 0),
        ("ent_beta", 1),
    ]
    assert [(item.edge.edge_id, item.active, item.effective_status) for item in current.edges] == [
        ("edge_alpha_uses_beta_new", True, "active"),
        ("edge_alpha_uses_beta_old", False, "superseded"),
    ]
    assert [(item.claim.claim_id, item.active) for item in current.claims] == [
        ("claim_alpha_mode_new", True),
        ("claim_alpha_mode_old", False),
        ("claim_alpha_mode_other", True),
    ]
    assert current.claims[0].contradicted_by_claim_ids == ("claim_alpha_mode_other",)
    assert current.claims[2].contradicted_by_claim_ids == ("claim_alpha_mode_new",)
    assert current.result_fingerprint == current.as_dict()["result_fingerprint"]
    assert current.as_dict() == traverse_graph(snapshot, _request()).as_dict()


def test_repeated_conflicts_keep_unique_contradicted_claim_ids() -> None:
    snapshot = _snapshot()
    repeated = replace(
        snapshot,
        conflicts=(
            snapshot.conflicts[0],
            replace(snapshot.conflicts[0], effective_at="2026-04-02T00:00:00Z"),
        ),
    )
    result = traverse_graph(
        repeated,
        replace(_request(), graph_fingerprint=repeated.graph_fingerprint),
    )

    assert len(result.conflicts) == 2
    assert result.claims[0].contradicted_by_claim_ids == ("claim_alpha_mode_other",)
    assert result.claims[2].contradicted_by_claim_ids == ("claim_alpha_mode_new",)


def test_directions_filters_depth_and_inactive_resolution_are_explicit() -> None:
    snapshot = _snapshot()
    incoming = traverse_graph(
        snapshot,
        _request(
            "historical-request-v1.json",
            start_entity_ids=["ent_gamma"],
            direction="incoming",
        ),
    )
    assert [item.entity.entity_id for item in incoming.entities] == [
        "ent_gamma",
        "ent_beta",
        "ent_alpha",
    ]

    filtered = traverse_graph(
        snapshot,
        _request(
            "historical-request-v1.json",
            relation_types=["provides.capability"],
        ),
    )
    assert [item.entity.entity_id for item in filtered.entities] == ["ent_alpha"]
    assert filtered.edges == ()

    zero_depth = traverse_graph(
        snapshot,
        _request(max_depth=0, include_inactive=False),
    )
    assert [item.entity.entity_id for item in zero_depth.entities] == ["ent_alpha"]
    assert zero_depth.edges == ()
    assert [item.claim.claim_id for item in zero_depth.claims] == [
        "claim_alpha_mode_new",
        "claim_alpha_mode_other",
    ]

    inactive_edge = traverse_graph(
        snapshot,
        _request(
            start_entity_ids=["ent_beta", "ent_gamma"],
            max_depth=0,
            direction="both",
        ),
    )
    assert [(item.edge.edge_id, item.effective_status) for item in inactive_edge.edges] == [
        ("edge_beta_provides_gamma", "retracted")
    ]
    internal_active_edge = traverse_graph(
        snapshot,
        _request(
            start_entity_ids=["ent_alpha", "ent_beta"],
            max_depth=0,
            direction="both",
        ),
    )
    assert [(item.edge.edge_id, item.effective_status) for item in internal_active_edge.edges] == [
        ("edge_alpha_uses_beta_old", "superseded")
    ]
    with pytest.raises(GraphResourceLimitError, match="max_edges=0"):
        traverse_graph(
            snapshot,
            replace(
                _request(start_entity_ids=["ent_beta", "ent_gamma"], max_depth=0),
                max_edges=0,
            ),
        )


def test_traversal_bounds_missing_entities_and_fingerprints_fail_without_partial_results() -> None:
    snapshot = _snapshot()
    with pytest.raises(TraversalValidationError, match="does not match"):
        traverse_graph(snapshot, replace(_request(), graph_fingerprint="sha256:" + "0" * 64))
    with pytest.raises(TraversalValidationError, match="do not exist"):
        traverse_graph(snapshot, replace(_request(), start_entity_ids=("ent_missing",)))
    with pytest.raises(GraphResourceLimitError, match="max_entities=1"):
        traverse_graph(snapshot, replace(_request(), max_entities=1))
    with pytest.raises(GraphResourceLimitError, match="max_edges=0"):
        traverse_graph(snapshot, replace(_request(), max_edges=0))
    with pytest.raises(GraphResourceLimitError, match="max_claims=1"):
        traverse_graph(snapshot, replace(_request(), max_claims=1))


def test_breadth_first_traversal_terminates_on_graph_cycles_without_duplicates() -> None:
    snapshot = _snapshot()
    source = snapshot.edges[0]
    cycle = ProjectedEdge(
        edge_id="edge_gamma_returns_alpha",
        source_entity_id="ent_gamma",
        target_entity_id="ent_alpha",
        relation_type="returns.to",
        valid_from="2026-01-01T00:00:00Z",
        valid_until=None,
        confidence=1.0,
        evidence_refs=source.evidence_refs,
        supersedes_edge_ids=(),
    )
    cyclic = GraphSnapshot(
        ledger_revision=snapshot.ledger_revision,
        policy=snapshot.policy,
        entities=snapshot.entities,
        edges=tuple(sorted((*snapshot.edges, cycle), key=lambda edge: edge.edge_id)),
        claims=snapshot.claims,
        conflicts=snapshot.conflicts,
    )
    request = replace(
        _request("historical-request-v1.json"),
        graph_fingerprint=cyclic.graph_fingerprint,
        direction="both",
        max_depth=4,
    )
    result = traverse_graph(cyclic, request)
    assert len(result.entities) == 3
    assert len({item.entity.entity_id for item in result.entities}) == 3
    assert len({item.edge.edge_id for item in result.edges}) == len(result.edges)


def test_traversal_failure_document_is_stable_and_public_functions_are_typed() -> None:
    failure = traversal_failure_document(TraversalValidationError("x" * 5_000))
    assert failure["error"]["code"] == "invalid_request"
    assert len(failure["error"]["message"]) == 4_096
    with pytest.raises(TypeError, match="GraphSnapshot"):
        traverse_graph(cast(Any, {}), _request())
    with pytest.raises(TypeError, match="TraversalRequest"):
        traverse_graph(_snapshot(), cast(Any, {}))
    with pytest.raises(TraversalValidationError, match="between 0 and 4"):
        traverse_graph(_snapshot(), replace(_request(), max_depth=5))
