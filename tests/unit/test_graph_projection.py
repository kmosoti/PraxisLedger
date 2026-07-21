import copy
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

import praxisledger.graph_projection as graph_projection
from praxisledger.graph_projection import (
    GraphProjectionReceipt,
    GraphResourceLimitError,
    GraphStorageError,
    GraphValidationError,
    ProjectionLimits,
    ProjectionPolicyError,
    build_graph_snapshot,
    default_projection_policy,
    effective_status,
    graph_projection_failure_document,
    parse_projection_policy,
    restore_graph_snapshot,
)
from praxisledger.ingestion import validate_event_document
from praxisledger.retrieval import EvidenceSnapshot

REPO_ROOT = Path(__file__).parents[2]
GRAPH_FIXTURES = REPO_ROOT / "fixtures/graph"
LEDGER_REVISION = "sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df"
GRAPH_FINGERPRINT = "sha256:779e59139c8ed8e7cc66d27d0689b1b7feed8e1e6f667f5d2ccec044c245dde4"


def _load(name: str) -> dict[str, Any]:
    value: object = json.loads((GRAPH_FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _events() -> list[dict[str, Any]]:
    return copy.deepcopy(cast(list[dict[str, Any]], _load("canonical-events-v1.json")["events"]))


def _policy_document() -> dict[str, Any]:
    return _load("projection-policy-v1.json")


def _snapshot(events: list[dict[str, Any]] | None = None) -> EvidenceSnapshot:
    records = tuple(validate_event_document(event) for event in (events or _events()))
    return EvidenceSnapshot(ledger_revision=LEDGER_REVISION, artifacts=(), events=records)


def _observation(events: list[dict[str, Any]], observation_id: str) -> dict[str, Any]:
    for event in events:
        for observation in event["observations"]:
            if observation["observation_id"] == observation_id:
                return cast(dict[str, Any], observation)
    raise AssertionError(f"missing fixture observation {observation_id}")


def test_default_policy_and_fixture_projection_are_deterministic_and_restorable() -> None:
    policy = parse_projection_policy(_policy_document())
    assert policy == default_projection_policy()
    assert policy.operation_for("entity.asserted") == "entity_asserted"
    assert policy.operation_for("note.recorded") is None

    first = build_graph_snapshot(_snapshot(), policy)
    second = build_graph_snapshot(_snapshot(list(reversed(_events()))), policy)

    assert first == second
    assert first.graph_fingerprint == GRAPH_FINGERPRINT
    assert [entity.entity_id for entity in first.entities] == [
        "ent_alpha",
        "ent_beta",
        "ent_gamma",
    ]
    assert "ent_hidden" not in {entity.entity_id for entity in first.entities}
    assert [edge.edge_id for edge in first.edges] == [
        "edge_alpha_uses_beta_new",
        "edge_alpha_uses_beta_old",
        "edge_beta_provides_gamma",
    ]
    assert first.edges[1].lifecycle[0].replacement_id == "edge_alpha_uses_beta_new"
    assert first.edges[2].lifecycle[0].status == "retracted"
    assert first.claims[1].lifecycle[0].status == "superseded"
    assert first.conflicts[0].as_dict()["evidence_refs"] == [
        {"event_id": "evt_graph_april", "observation_id": "obs_claim_mode_conflict"}
    ]

    restored = restore_graph_snapshot(
        ledger_revision=first.ledger_revision,
        policy_document=first.policy.as_dict(),
        entity_documents=[entity.as_dict() for entity in first.entities],
        edge_documents=[edge.as_dict() for edge in first.edges],
        claim_documents=[claim.as_dict() for claim in first.claims],
        conflict_documents=[conflict.as_dict() for conflict in first.conflicts],
    )
    assert restored == first
    assert restored.graph_fingerprint == GRAPH_FINGERPRINT


def test_interval_and_lifecycle_folding_is_inclusive_then_exclusive() -> None:
    edge = build_graph_snapshot(_snapshot(), default_projection_policy()).edges[1]
    before = datetime(2025, 12, 31, tzinfo=UTC)
    at_start = datetime(2026, 1, 1, tzinfo=UTC)
    before_supersession = datetime(2026, 2, 28, 23, 59, 59, tzinfo=UTC)
    at_supersession = datetime(2026, 3, 1, tzinfo=UTC)

    assert effective_status(
        edge.valid_from, edge.valid_until, "active", edge.lifecycle, before
    ) == (False, "active")
    assert effective_status(
        edge.valid_from, edge.valid_until, "active", edge.lifecycle, at_start
    ) == (True, "active")
    assert effective_status(
        edge.valid_from, edge.valid_until, "active", edge.lifecycle, before_supersession
    ) == (True, "active")
    assert effective_status(
        edge.valid_from, edge.valid_until, "active", edge.lifecycle, at_supersession
    ) == (False, "superseded")
    assert effective_status(
        edge.valid_from,
        "2026-02-01T00:00:00Z",
        "active",
        (),
        datetime(2026, 2, 1, tzinfo=UTC),
    ) == (False, "active")


def test_projection_policy_rejects_open_or_unsafe_boundaries() -> None:
    cases: list[tuple[str, object]] = []
    wrong_version = _policy_document()
    wrong_version["schema_version"] = "praxisledger.projection_policy/v2"
    cases.append(("schema_version", wrong_version))
    missing_operation = _policy_document()
    del missing_operation["operations"]["edge_retracted"]
    cases.append(("fields are invalid", missing_operation))
    duplicate_kind = _policy_document()
    duplicate_kind["operations"]["edge_retracted"] = "edge.asserted"
    cases.append(("must be unique", duplicate_kind))
    boolean_limit = _policy_document()
    boolean_limit["limits"]["max_edges"] = True
    cases.append(("must be an integer", boolean_limit))
    oversized_limit = _policy_document()
    oversized_limit["limits"]["max_operations"] = 10_001
    cases.append(("between 1 and 10000", oversized_limit))
    bad_id = _policy_document()
    bad_id["policy_id"] = "unsafe"
    cases.append(("valid policy ID", bad_id))
    non_json = _policy_document()
    non_json["limits"]["max_edges"] = float("nan")
    cases.append(("bounded canonical JSON", non_json))

    for message, document in cases:
        with pytest.raises(ProjectionPolicyError, match=message):
            parse_projection_policy(cast(dict[str, object], document))


def test_projection_rejects_missing_references_intervals_and_implicit_lifecycle() -> None:
    cases: list[tuple[str, list[dict[str, Any]]]] = []
    missing_entity = _events()
    _observation(missing_entity, "obs_edge_beta_gamma")["attributes"]["document"][
        "target_entity_id"
    ] = "ent_missing"
    cases.append(("missing entities", missing_entity))
    invalid_interval = _events()
    edge_document = _observation(invalid_interval, "obs_edge_beta_gamma")["attributes"]["document"]
    edge_document["valid_until"] = edge_document["valid_from"]
    cases.append(("later than valid_from", invalid_interval))
    missing_evidence = _events()
    _observation(missing_evidence, "obs_entity_alpha")["attributes"]["document"]["evidence_refs"][
        0
    ]["observation_id"] = "obs_missing"
    cases.append(("missing event/observation", missing_evidence))
    implicit_status = _events()
    _observation(implicit_status, "obs_edge_beta_gamma")["attributes"]["document"]["status"] = (
        "retracted"
    )
    cases.append(("use lifecycle evidence", implicit_status))
    bad_claim_object = _events()
    _observation(bad_claim_object, "obs_claim_mode_old")["attributes"]["document"]["object"] = {
        "entity_id": "ent_alpha",
        "value": "legacy",
    }
    cases.append(("exactly entity_id or value", bad_claim_object))
    early_derivation = _events()
    _observation(early_derivation, "obs_claim_mode_old")["attributes"]["document"]["derived_at"] = (
        "2025-12-31T23:59:59Z"
    )
    cases.append(("must not precede", early_derivation))

    for message, events in cases:
        with pytest.raises(GraphValidationError, match=message):
            build_graph_snapshot(_snapshot(events), default_projection_policy())


def test_projection_rejects_duplicate_lifecycle_cycles_and_invalid_conflicts() -> None:
    duplicate = _events()
    duplicate[-1]["observations"].append(
        {
            "observation_id": "obs_edge_old_retracted_too",
            "kind": "edge.retracted",
            "body": "Ambiguous second lifecycle operation.",
            "attributes": {
                "target_id": "edge_alpha_uses_beta_old",
                "effective_at": "2026-04-01T00:00:00Z",
            },
        }
    )
    with pytest.raises(GraphValidationError, match="ambiguous duplicate lifecycle"):
        build_graph_snapshot(_snapshot(duplicate), default_projection_policy())

    cyclic = _events()
    cyclic[-1]["observations"].append(
        {
            "observation_id": "obs_edge_new_superseded_cycle",
            "kind": "edge.superseded",
            "body": "Invalid reverse supersession.",
            "attributes": {
                "target_id": "edge_alpha_uses_beta_new",
                "replacement_id": "edge_alpha_uses_beta_old",
                "effective_at": "2026-04-01T00:00:00Z",
            },
        }
    )
    with pytest.raises(GraphValidationError, match="contains a cycle"):
        build_graph_snapshot(_snapshot(cyclic), default_projection_policy())

    unrelated = _events()
    _observation(unrelated, "obs_claim_mode_other")["attributes"]["document"]["predicate"] = (
        "capability.unrelated"
    )
    with pytest.raises(GraphValidationError, match="share a subject entity and predicate"):
        build_graph_snapshot(_snapshot(unrelated), default_projection_policy())

    same_object = _events()
    _observation(same_object, "obs_claim_mode_other")["attributes"]["document"]["object"] = {
        "value": "modern"
    }
    with pytest.raises(GraphValidationError, match="different objects"):
        build_graph_snapshot(_snapshot(same_object), default_projection_policy())


def test_projection_limits_and_storage_restoration_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy_document = _policy_document()
    policy_document["limits"]["max_entities"] = 2
    with pytest.raises(GraphResourceLimitError, match="limit is 2"):
        build_graph_snapshot(_snapshot(), parse_projection_policy(policy_document))

    snapshot = build_graph_snapshot(_snapshot(), default_projection_policy())
    stored_policy = snapshot.policy.as_dict()
    stored_policy["limits"]["max_entities"] = 2
    with pytest.raises(GraphStorageError, match="stored graph snapshot is invalid"):
        restore_graph_snapshot(
            ledger_revision=snapshot.ledger_revision,
            policy_document=stored_policy,
            entity_documents=[entity.as_dict() for entity in snapshot.entities],
            edge_documents=[edge.as_dict() for edge in snapshot.edges],
            claim_documents=[claim.as_dict() for claim in snapshot.claims],
            conflict_documents=[conflict.as_dict() for conflict in snapshot.conflicts],
        )

    corrupted_edges = [edge.as_dict() for edge in snapshot.edges]
    corrupted_edges[1]["lifecycle"][0]["replacement_id"] = "edge_missing"
    with pytest.raises(GraphStorageError, match="stored graph snapshot is invalid"):
        restore_graph_snapshot(
            ledger_revision=snapshot.ledger_revision,
            policy_document=snapshot.policy.as_dict(),
            entity_documents=[entity.as_dict() for entity in snapshot.entities],
            edge_documents=corrupted_edges,
            claim_documents=[claim.as_dict() for claim in snapshot.claims],
            conflict_documents=[conflict.as_dict() for conflict in snapshot.conflicts],
        )

    monkeypatch.setattr(graph_projection, "MAX_GRAPH_SNAPSHOT_BYTES", 10)
    with pytest.raises(GraphResourceLimitError, match="serialized bytes"):
        build_graph_snapshot(_snapshot(), default_projection_policy())


def test_projection_receipt_and_failure_documents_are_stable_and_bounded() -> None:
    receipt = GraphProjectionReceipt(
        ledger_revision=LEDGER_REVISION,
        policy_id="policy_temporal_graph_v1",
        policy_fingerprint="sha256:" + "2" * 64,
        graph_fingerprint=GRAPH_FINGERPRINT,
        entity_count=3,
        edge_count=3,
        claim_count=3,
        conflict_count=1,
    )
    assert receipt.as_dict()["operation"] == "rebuild"
    failure = graph_projection_failure_document(GraphValidationError("x" * 5_000))
    assert failure["ok"] is False
    assert failure["error"]["code"] == "invalid_projection"
    assert len(failure["error"]["message"]) == 4_096


def test_projection_public_functions_reject_wrong_python_types() -> None:
    with pytest.raises(TypeError, match="EvidenceSnapshot"):
        build_graph_snapshot(cast(Any, {}), default_projection_policy())
    with pytest.raises(TypeError, match="ProjectionPolicy"):
        build_graph_snapshot(_snapshot(), cast(Any, {}))


def test_projection_covers_explicit_claim_lifecycle_and_schema_boundaries() -> None:
    retracted = _events()
    retracted[-1]["observations"].append(
        {
            "observation_id": "obs_claim_other_retracted",
            "kind": "claim.retracted",
            "body": "The candidate claim was explicitly retracted.",
            "attributes": {
                "target_id": "claim_alpha_mode_other",
                "effective_at": "2026-05-01T00:00:00Z",
            },
        }
    )
    projected = build_graph_snapshot(_snapshot(retracted), default_projection_policy())
    assert projected.claims[2].lifecycle[0].status == "retracted"

    superseded = _events()
    superseded[-1]["observations"].append(
        {
            "observation_id": "obs_claim_other_superseded",
            "kind": "claim.superseded",
            "body": "The accepted claim explicitly replaced the candidate claim.",
            "attributes": {
                "target_id": "claim_alpha_mode_other",
                "replacement_id": "claim_alpha_mode_new",
                "effective_at": "2026-05-01T00:00:00Z",
            },
        }
    )
    projected = build_graph_snapshot(_snapshot(superseded), default_projection_policy())
    assert projected.claims[2].lifecycle[0].replacement_id == "claim_alpha_mode_new"

    edge_array = _events()
    new_edge = _observation(edge_array, "obs_edge_alpha_beta_new")["attributes"]["document"]
    new_edge["supersedes_edge_ids"] = ["edge_alpha_uses_beta_old"]
    lifecycle_event = next(event for event in edge_array if event["event_id"] == "evt_graph_march")
    lifecycle_event["observations"] = [
        observation
        for observation in lifecycle_event["observations"]
        if observation["observation_id"] != "obs_edge_alpha_beta_superseded"
    ]
    projected = build_graph_snapshot(_snapshot(edge_array), default_projection_policy())
    assert projected.edges[1].lifecycle[0].evidence_refs == projected.edges[0].evidence_refs

    cases: list[tuple[str, list[dict[str, Any]]]] = []
    entity_version = _events()
    _observation(entity_version, "obs_entity_alpha")["attributes"]["document"]["schema_version"] = (
        "praxisledger.entity/v2"
    )
    cases.append(("entity.schema_version", entity_version))
    edge_version = _events()
    _observation(edge_version, "obs_edge_beta_gamma")["attributes"]["document"][
        "schema_version"
    ] = "praxisledger.graph_edge/v2"
    cases.append(("edge.schema_version", edge_version))
    claim_version = _events()
    _observation(claim_version, "obs_claim_mode_old")["attributes"]["document"][
        "schema_version"
    ] = "praxisledger.claim/v2"
    cases.append(("claim.schema_version", claim_version))
    claim_status = _events()
    _observation(claim_status, "obs_claim_mode_old")["attributes"]["document"]["status"] = (
        "superseded"
    )
    cases.append(("use lifecycle evidence", claim_status))
    for message, events in cases:
        with pytest.raises(GraphValidationError, match=message):
            build_graph_snapshot(_snapshot(events), default_projection_policy())


def test_projection_rejects_ambiguous_identity_evidence_and_supersession_edges() -> None:
    cases: list[tuple[str, list[dict[str, Any]]]] = []
    duplicate_entity = _events()
    _observation(duplicate_entity, "obs_entity_beta")["attributes"]["document"]["entity_id"] = (
        "ent_alpha"
    )
    cases.append(("duplicate projected entity", duplicate_entity))
    duplicate_alias = _events()
    _observation(duplicate_alias, "obs_entity_alpha")["attributes"]["document"]["aliases"] = [
        "alpha",
        "alpha",
    ]
    cases.append(("unique strings", duplicate_alias))
    empty_evidence = _events()
    _observation(empty_evidence, "obs_entity_alpha")["attributes"]["document"]["evidence_refs"] = []
    cases.append(("between 1 and", empty_evidence))
    duplicate_evidence = _events()
    reference = _observation(duplicate_evidence, "obs_entity_alpha")["attributes"]["document"][
        "evidence_refs"
    ][0]
    _observation(duplicate_evidence, "obs_entity_alpha")["attributes"]["document"][
        "evidence_refs"
    ] = [reference, copy.deepcopy(reference)]
    cases.append(("unique references", duplicate_evidence))
    missing_enclosing = _events()
    _observation(missing_enclosing, "obs_entity_alpha")["attributes"]["document"][
        "evidence_refs"
    ] = [{"event_id": "evt_graph_assertions", "observation_id": "obs_entity_beta"}]
    cases.append(("must cite its enclosing", missing_enclosing))
    missing_edge = _events()
    _observation(missing_edge, "obs_edge_alpha_beta_new")["attributes"]["document"][
        "supersedes_edge_ids"
    ] = ["edge_missing"]
    cases.append(("supersedes missing edge", missing_edge))
    missing_claim = _events()
    _observation(missing_claim, "obs_claim_mode_new")["attributes"]["document"][
        "supersedes_claim_ids"
    ] = ["claim_missing"]
    cases.append(("supersedes missing claim", missing_claim))
    duplicate_supersedes = _events()
    _observation(duplicate_supersedes, "obs_claim_mode_new")["attributes"]["document"][
        "supersedes_claim_ids"
    ] = ["claim_alpha_mode_old", "claim_alpha_mode_old"]
    cases.append(("unique IDs", duplicate_supersedes))
    for message, events in cases:
        with pytest.raises(GraphValidationError, match=message):
            build_graph_snapshot(_snapshot(events), default_projection_policy())


def test_projection_rejects_invalid_lifecycle_and_conflict_operations() -> None:
    cases: list[tuple[str, list[dict[str, Any]]]] = []
    missing_target = _events()
    _observation(missing_target, "obs_edge_beta_gamma_retracted")["attributes"]["target_id"] = (
        "edge_missing"
    )
    cases.append(("lifecycle references missing", missing_target))
    early_retraction = _events()
    _observation(early_retraction, "obs_edge_beta_gamma_retracted")["attributes"][
        "effective_at"
    ] = "2025-12-31T00:00:00Z"
    cases.append(("precedes its valid_from", early_retraction))
    missing_replacement = _events()
    _observation(missing_replacement, "obs_edge_alpha_beta_superseded")["attributes"][
        "replacement_id"
    ] = "edge_missing"
    cases.append(("missing replacement", missing_replacement))
    self_replacement = _events()
    _observation(self_replacement, "obs_edge_alpha_beta_superseded")["attributes"][
        "replacement_id"
    ] = "edge_alpha_uses_beta_old"
    cases.append(("cannot supersede itself", self_replacement))
    early_replacement = _events()
    _observation(early_replacement, "obs_edge_alpha_beta_superseded")["attributes"][
        "effective_at"
    ] = "2026-02-01T00:00:00Z"
    cases.append(("precedes replacement valid_from", early_replacement))
    early_implicit_replacement = _events()
    _observation(early_implicit_replacement, "obs_claim_mode_old")["attributes"]["document"][
        "valid_from"
    ] = "2026-03-02T00:00:00Z"
    _observation(early_implicit_replacement, "obs_claim_mode_old")["attributes"]["document"][
        "derived_at"
    ] = "2026-03-02T00:00:00Z"
    cases.append(("lifecycle precedes valid_from", early_implicit_replacement))
    self_conflict = _events()
    _observation(self_conflict, "obs_claim_mode_conflict")["attributes"]["right_claim_id"] = (
        "claim_alpha_mode_new"
    )
    cases.append(("cannot contradict a claim with itself", self_conflict))
    missing_conflict_claim = _events()
    _observation(missing_conflict_claim, "obs_claim_mode_conflict")["attributes"][
        "right_claim_id"
    ] = "claim_missing"
    cases.append(("references a missing claim", missing_conflict_claim))
    early_conflict = _events()
    _observation(early_conflict, "obs_claim_mode_conflict")["attributes"]["effective_at"] = (
        "2026-03-15T00:00:00Z"
    )
    cases.append(("precedes one of its claims", early_conflict))
    duplicate_conflict = _events()
    duplicate_conflict[-1]["observations"].append(
        {
            "observation_id": "obs_claim_mode_conflict_duplicate",
            "kind": "claim.contradicted",
            "body": "Duplicate explicit contradiction.",
            "attributes": copy.deepcopy(
                _observation(duplicate_conflict, "obs_claim_mode_conflict")["attributes"]
            ),
        }
    )
    cases.append(("duplicate contradiction", duplicate_conflict))
    for message, events in cases:
        with pytest.raises(GraphValidationError, match=message):
            build_graph_snapshot(_snapshot(events), default_projection_policy())


def test_projection_hard_operation_revision_and_value_boundaries() -> None:
    with pytest.raises(GraphValidationError, match="ledger revision"):
        build_graph_snapshot(
            replace(_snapshot(), ledger_revision="unsafe"), default_projection_policy()
        )
    policy = default_projection_policy()
    invalid_typed_policy = replace(
        policy,
        limits=replace(policy.limits, max_entities=5_001),
    )
    with pytest.raises(ProjectionPolicyError, match="between 1 and 5000"):
        build_graph_snapshot(_snapshot(), invalid_typed_policy)

    tiny = replace(
        policy,
        limits=ProjectionLimits(
            max_operations=1,
            max_entities=policy.limits.max_entities,
            max_edges=policy.limits.max_edges,
            max_claims=policy.limits.max_claims,
            max_conflicts=policy.limits.max_conflicts,
        ),
    )
    with pytest.raises(GraphResourceLimitError, match="more than 1 operations"):
        build_graph_snapshot(_snapshot(), tiny)

    entity_object = _events()
    _observation(entity_object, "obs_claim_mode_other")["attributes"]["document"]["object"] = {
        "entity_id": "ent_beta"
    }
    _observation(entity_object, "obs_claim_mode_conflict")["kind"] = "note.recorded"
    projected = build_graph_snapshot(_snapshot(entity_object), default_projection_policy())
    assert projected.claims[2].object_value() == {"entity_id": "ent_beta"}

    missing_object_entity = _events()
    _observation(missing_object_entity, "obs_claim_mode_other")["attributes"]["document"][
        "object"
    ] = {"entity_id": "ent_missing"}
    _observation(missing_object_entity, "obs_claim_mode_conflict")["kind"] = "note.recorded"
    with pytest.raises(GraphValidationError, match="missing entities"):
        build_graph_snapshot(_snapshot(missing_object_entity), default_projection_policy())

    bad_confidence = _events()
    _observation(bad_confidence, "obs_edge_beta_gamma")["attributes"]["document"]["confidence"] = (
        True
    )
    with pytest.raises(GraphValidationError, match="finite number"):
        build_graph_snapshot(_snapshot(bad_confidence), default_projection_policy())


def test_stored_projection_parser_defends_every_json_and_order_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = build_graph_snapshot(_snapshot(), default_projection_policy())

    def restore(
        *,
        ledger_revision: str = snapshot.ledger_revision,
        entity_documents: list[dict[str, Any]] | None = None,
    ) -> object:
        return restore_graph_snapshot(
            ledger_revision=ledger_revision,
            policy_document=snapshot.policy.as_dict(),
            entity_documents=(
                entity_documents
                if entity_documents is not None
                else [entity.as_dict() for entity in snapshot.entities]
            ),
            edge_documents=[edge.as_dict() for edge in snapshot.edges],
            claim_documents=[claim.as_dict() for claim in snapshot.claims],
            conflict_documents=[conflict.as_dict() for conflict in snapshot.conflicts],
        )

    with pytest.raises(GraphStorageError, match="ledger revision"):
        restore(ledger_revision="unsafe")
    with pytest.raises(GraphStorageError, match="stored graph snapshot is invalid"):
        restore(entity_documents=[snapshot.entities[0].as_dict()] * 2)

    evidence = [{"event_id": "evt_graph_april", "observation_id": "obs_claim_mode_conflict"}]
    with pytest.raises(GraphValidationError, match="status is invalid"):
        graph_projection._stored_lifecycle(
            [
                {
                    "effective_at": "2026-05-01T00:00:00Z",
                    "status": "unknown",
                    "evidence_refs": evidence,
                }
            ],
            "claim",
        )
    with pytest.raises(GraphValidationError, match="not deterministic"):
        graph_projection._stored_lifecycle(
            [
                {
                    "effective_at": "2026-06-01T00:00:00Z",
                    "status": "retracted",
                    "evidence_refs": evidence,
                },
                {
                    "effective_at": "2026-05-01T00:00:00Z",
                    "status": "retracted",
                    "evidence_refs": evidence,
                },
            ],
            "claim",
        )
    with pytest.raises(GraphValidationError, match="not canonical"):
        graph_projection._parse_stored_conflict(
            {
                "left_claim_id": "claim_zeta",
                "right_claim_id": "claim_alpha",
                "effective_at": "2026-05-01T00:00:00Z",
                "evidence_refs": evidence,
            }
        )
    with pytest.raises(GraphStorageError, match="invalid JSON"):
        graph_projection._json_object("{", "value")
    with pytest.raises(GraphStorageError, match="must be an object"):
        graph_projection._json_object("[]", "value")
    with pytest.raises(GraphValidationError, match="must be an object"):
        graph_projection._object([], "value")
    with pytest.raises(GraphValidationError, match="must be an array"):
        graph_projection._array({}, "value")
    with pytest.raises(GraphValidationError, match="non-empty string"):
        graph_projection._bounded_string("", 5, "value")
    with pytest.raises(GraphValidationError, match="valid type name"):
        graph_projection._type_name("Not Valid", "value")
    with pytest.raises(GraphValidationError, match="RFC 3339"):
        graph_projection.parse_timestamp("not-a-time", "value")
    assert graph_projection.parse_timestamp("2026-12-31T23:59:60Z", "value")[1].year == 2027
    with pytest.raises(GraphValidationError, match="finite number"):
        graph_projection._confidence(float("nan"), "value")
    monkeypatch.setattr(graph_projection, "MAX_PROJECTED_RECORDS", 0)
    with pytest.raises(GraphResourceLimitError, match="too many IDs"):
        graph_projection._identifier_array(["claim_alpha"], "claim", "value")
    monkeypatch.setattr(graph_projection, "MAX_PROJECTED_RECORDS", 10_000)
    monkeypatch.setattr(graph_projection, "MAX_GRAPH_SNAPSHOT_BYTES", 10)
    with pytest.raises(GraphResourceLimitError, match="stored graph snapshot"):
        restore()


def test_projection_accepts_a_non_null_ordered_interval() -> None:
    events = _events()
    _observation(events, "obs_edge_beta_gamma")["attributes"]["document"]["valid_until"] = (
        "2027-01-01T00:00:00Z"
    )
    projected = build_graph_snapshot(_snapshot(events), default_projection_policy())
    assert projected.edges[2].valid_until == "2027-01-01T00:00:00Z"
