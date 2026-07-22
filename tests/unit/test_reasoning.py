import copy
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import praxisledger.reasoning as reasoning
from praxisledger.graph_traversal import TraversalResult
from praxisledger.reasoning import (
    ActiveConflict,
    Query,
    ReasoningReplayMismatchError,
    ReasoningResourceLimitError,
    ReasoningRevisionMismatchError,
    ReasoningValidationError,
    ReasonPolicy,
    SelectedEvidence,
    build_reason_plan,
    build_reason_result,
    default_reason_policy,
    parse_reason_request,
    parse_reason_result,
    parse_reason_result_bytes,
    reasoning_failure_document,
    replay_reason_result,
    retrieval_request_document,
    traversal_request_document,
)
from praxisledger.retrieval import (
    EvidenceSnapshot,
    RetrievalResult,
    RetrievalValidationError,
    parse_retrieval_request,
)

REPO_ROOT = Path(__file__).parents[2]
CONTRACT_FIXTURES = REPO_ROOT / "fixtures/contracts/valid"
REASON_FIXTURES = REPO_ROOT / "fixtures/reasoning"
DIGEST = "sha256:" + "1" * 64


def _load(path: Path) -> dict[str, Any]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _request_document() -> dict[str, Any]:
    return copy.deepcopy(_load(CONTRACT_FIXTURES / "reason_request.json"))


def _result_document() -> dict[str, Any]:
    return copy.deepcopy(_load(CONTRACT_FIXTURES / "reason_result.json"))


def _claim(
    claim_id: str = "claim_test",
    *,
    value: object = "value",
    predicate: str = "capability.mode",
    confidence: float = 0.8,
    event_id: str = "evt_test",
    observation_id: str = "obs_test",
) -> dict[str, Any]:
    return {
        "schema_version": "praxisledger.claim/v1",
        "claim_id": claim_id,
        "subject_entity_id": "ent_test",
        "predicate": predicate,
        "object": {"value": value},
        "valid_from": "2026-01-01T00:00:00Z",
        "valid_until": None,
        "confidence": confidence,
        "status": "accepted",
        "derived_at": "2026-01-01T00:00:01Z",
        "evidence_refs": [{"event_id": event_id, "observation_id": observation_id}],
        "supersedes_claim_ids": [],
    }


def _selected(event_id: str = "evt_test", observation_id: str = "obs_test") -> SelectedEvidence:
    return SelectedEvidence(
        event_id,
        observation_id,
        "selected evidence",
        ("evidence_aggregation", "claim_derivation"),
    )


def _query(query_class: str = "fact_recovery", *, minimum_confidence: float | None = None) -> Query:
    return Query(
        query_id="qry_test",
        query_text="What is supported?",
        query_class=cast(Any, query_class),
        modes=("exact",),
        limit=10,
        minimum_confidence=minimum_confidence,
    )


def test_policy_request_retrieval_and_fixed_plan_documents_are_canonical() -> None:
    policy = default_reason_policy()
    assert policy.as_dict() == _load(CONTRACT_FIXTURES / "reason_policy_v2.json")
    assert (
        policy.policy_fingerprint
        == "sha256:7c0bed44b709a3923b45da1506dc1d7c1b6e700a7d41ea51012b1b02d79f127e"
    )

    request = parse_reason_request(_request_document())
    assert request.as_dict() == _request_document()
    assert request.query.minimum_confidence is None
    assert build_reason_plan(request).plan_id == "plan_fact_recovery_v2"
    assert build_reason_plan(request, policy).policy_fingerprint == policy.policy_fingerprint

    invalid_typed = replace(
        request,
        query=replace(request.query, modes=cast(Any, ("vector",)), limit=0),
    )
    with pytest.raises(ReasoningValidationError, match="unsupported mode"):
        build_reason_plan(invalid_typed)
    with pytest.raises(TypeError, match="ReasonRequest"):
        build_reason_plan(cast(Any, request.as_dict()))
    with pytest.raises(ReasoningValidationError, match="built-in reason policy"):
        build_reason_plan(request, replace(policy, max_source_claims=1))

    retrieval = parse_retrieval_request(
        {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_full_document",
            "ledger_revision": DIGEST,
            "exact": [{"kind": "event", "id": "evt_test"}],
            "lexical": {"match": "any", "terms": ["Alpha"], "phrases": ["Alpha mode"]},
            "filters": {
                "event_types": ["test.event"],
                "observation_kinds": ["test.value"],
                "media_types": ["text/plain"],
            },
            "limit": 2,
        }
    )
    assert retrieval_request_document(retrieval) == {
        "schema_version": "praxisledger.retrieval_request/v1",
        "request_id": "ret_full_document",
        "ledger_revision": DIGEST,
        "exact": [{"kind": "event", "id": "evt_test"}],
        "lexical": {"match": "any", "terms": ["Alpha"], "phrases": ["Alpha mode"]},
        "filters": {
            "event_types": ["test.event"],
            "observation_kinds": ["test.value"],
            "media_types": ["text/plain"],
        },
        "limit": 2,
    }


def test_graph_only_request_and_policy_owned_traversals_are_explicit() -> None:
    document = {
        "schema_version": "praxisledger.reason_request/v1",
        "request_id": "rsn_graph_only",
        "ledger_revision": DIGEST,
        "query": {
            "schema_version": "praxisledger.query/v1",
            "query_id": "qry_graph_only",
            "query_text": "What was the temporal state?",
            "query_class": "temporal_state",
            "as_of": "2026-02-01T00:00:00Z",
            "entity_ids": ["ent_beta", "ent_alpha"],
            "retrieval": {"modes": ["temporal"], "limit": 100},
            "minimum_confidence": 0.5,
        },
    }
    request = parse_reason_request(document)
    assert request.retrieval_request is None
    assert request.query.entity_ids == ("ent_alpha", "ent_beta")
    assert request.query.minimum_confidence == 0.5
    traversal = traversal_request_document(request, DIGEST, ReasonPolicy())
    assert traversal["max_depth"] == 0
    assert traversal["include_inactive"] is True
    assert traversal["max_entities"] == 500
    assert traversal["max_edges"] == 1000
    assert traversal["max_claims"] == 100
    assert cast(str, traversal["request_id"]).startswith("trav_reason_")

    capability = parse_reason_request(_load(REASON_FIXTURES / "capability-request-v1.json"))
    traversal = traversal_request_document(capability, DIGEST)
    assert traversal["max_depth"] == 2
    assert traversal["include_inactive"] is False

    invalid = replace(request, query=replace(request.query, as_of=None))
    with pytest.raises(ReasoningValidationError, match="require as_of"):
        traversal_request_document(invalid, DIGEST)


def _delete(document: dict[str, Any], key: str) -> None:
    del document[key]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: _delete(d, "request_id"), "fields are invalid"),
        (lambda d: d.update(schema_version="praxisledger.reason_request/v2"), "schema_version"),
        (lambda d: d.update(request_id="unsafe"), "request.request_id"),
        (lambda d: d.update(ledger_revision="latest"), "ledger_revision"),
        (lambda d: d["query"].update(schema_version="praxisledger.query/v2"), "query.schema"),
        (lambda d: d["query"].update(query_id="bad"), "query.query_id"),
        (lambda d: d["query"].update(query_text=""), "query.query_text"),
        (lambda d: d["query"].update(query_class="custom"), "query_class"),
        (lambda d: d["query"].update(retrieval=[]), "retrieval must be an object"),
        (lambda d: d["query"]["retrieval"].update(modes=[]), "modes must contain"),
        (lambda d: d["query"]["retrieval"].update(modes=["exact", "exact"]), "unique"),
        (lambda d: d["query"]["retrieval"].update(modes=["vector"]), "unsupported mode"),
        (lambda d: d["query"]["retrieval"].update(limit=True), "must be an integer"),
        (lambda d: d["query"].update(as_of="yesterday"), "date-time"),
        (lambda d: d["query"].update(entity_ids=["ent_test"] * 33), "more than 32"),
        (lambda d: d["query"].update(entity_ids=["ent_test", "ent_test"]), "unique"),
        (lambda d: d["query"].update(minimum_confidence=True), "must be a number"),
        (lambda d: d["query"].update(minimum_confidence=1.1), "between 0 and 1"),
        (lambda d: _delete(d, "retrieval_request"), "require explicit retrieval"),
        (
            lambda d: d["retrieval_request"].update(ledger_revision=DIGEST),
            "must equal request",
        ),
        (lambda d: d["retrieval_request"].update(limit=9), "limit must equal"),
        (
            lambda d: d["query"]["retrieval"].update(modes=["lexical"]),
            "exact mode and exact selectors",
        ),
    ],
)
def test_reason_request_rejects_invalid_or_ambiguous_inputs(
    mutate: Callable[[dict[str, Any]], None], message: str
) -> None:
    document = _request_document()
    mutate(document)
    with pytest.raises((ReasoningValidationError, RetrievalValidationError), match=message):
        parse_reason_request(document)


@pytest.mark.parametrize(
    ("query_class", "modes", "with_retrieval", "message"),
    [
        ("fact_recovery", ["graph"], False, "fact_recovery requires"),
        ("temporal_state", ["exact"], True, "temporal_state requires"),
        (
            "contradiction_supersession",
            ["exact", "graph"],
            True,
            "requires graph and temporal",
        ),
        (
            "capability_synthesis",
            ["graph", "temporal"],
            False,
            "requires graph, temporal",
        ),
    ],
)
def test_query_class_requirements_are_not_inferred_from_prose(
    query_class: str, modes: list[str], with_retrieval: bool, message: str
) -> None:
    document = _request_document()
    query = document["query"]
    query.update(
        query_class=query_class,
        as_of="2026-01-01T00:00:00Z",
        entity_ids=["ent_test"],
    )
    query["retrieval"]["modes"] = modes
    if not with_retrieval:
        document.pop("retrieval_request", None)
    with pytest.raises(ReasoningValidationError, match=message):
        parse_reason_request(document)


def test_graph_modes_require_temporal_operands_and_disallow_retrieval_without_modes() -> None:
    document = _request_document()
    document["query"]["retrieval"]["modes"] = ["exact", "graph"]
    with pytest.raises(ReasoningValidationError, match="require as_of and entity_ids"):
        parse_reason_request(document)

    document = _request_document()
    document["query"].update(
        query_class="temporal_state",
        as_of="2026-01-01T00:00:00Z",
        entity_ids=["ent_test"],
    )
    document["query"]["retrieval"]["modes"] = ["temporal"]
    with pytest.raises(ReasoningValidationError, match="not allowed"):
        parse_reason_request(document)


def test_build_reason_result_rejects_mismatched_operator_outputs() -> None:
    request = parse_reason_request(_request_document())
    snapshot = EvidenceSnapshot(request.ledger_revision, (), ())
    assert request.retrieval_request is not None
    empty = RetrievalResult(request.retrieval_request.request_id, request.ledger_revision, ())
    wrong_revision = replace(empty, ledger_revision=DIGEST)
    with pytest.raises(ReasoningRevisionMismatchError, match="current ledger"):
        build_reason_result(
            request,
            replace(snapshot, ledger_revision=DIGEST),
            retrieval_result=empty,
            traversal_result=None,
            index_fingerprint=None,
            graph_fingerprint=None,
        )
    with pytest.raises(ReasoningRevisionMismatchError, match="retrieval result"):
        build_reason_result(
            request,
            snapshot,
            retrieval_result=wrong_revision,
            traversal_result=None,
            index_fingerprint=None,
            graph_fingerprint=None,
        )
    with pytest.raises(ReasoningValidationError, match="declared request"):
        build_reason_result(
            request,
            snapshot,
            retrieval_result=replace(empty, request_id="ret_other"),
            traversal_result=None,
            index_fingerprint=None,
            graph_fingerprint=None,
        )
    with pytest.raises(ReasoningValidationError, match="retrieval operator presence"):
        build_reason_result(
            request,
            snapshot,
            retrieval_result=None,
            traversal_result=None,
            index_fingerprint=None,
            graph_fingerprint=None,
        )

    graph_request = parse_reason_request(_load(REASON_FIXTURES / "fact-request-v1.json"))
    graph_snapshot = EvidenceSnapshot(graph_request.ledger_revision, (), ())
    traversal = TraversalResult(
        "trav_test",
        graph_request.ledger_revision,
        DIGEST,
        cast(str, graph_request.query.as_of),
        (),
        (),
        (),
        (),
    )
    assert graph_request.retrieval_request is not None
    graph_retrieval = RetrievalResult(
        graph_request.retrieval_request.request_id, graph_request.ledger_revision, ()
    )
    with pytest.raises(ReasoningRevisionMismatchError, match="traversal result"):
        build_reason_result(
            graph_request,
            graph_snapshot,
            retrieval_result=graph_retrieval,
            traversal_result=replace(traversal, ledger_revision=DIGEST),
            index_fingerprint=None,
            graph_fingerprint=DIGEST,
        )
    with pytest.raises(ReasoningValidationError, match="graph_fingerprint"):
        build_reason_result(
            graph_request,
            graph_snapshot,
            retrieval_result=graph_retrieval,
            traversal_result=traversal,
            index_fingerprint=None,
            graph_fingerprint="sha256:" + "2" * 64,
        )
    with pytest.raises(ReasoningValidationError, match="query as_of"):
        build_reason_result(
            graph_request,
            graph_snapshot,
            retrieval_result=graph_retrieval,
            traversal_result=replace(traversal, as_of="2026-01-02T00:00:00Z"),
            index_fingerprint=None,
            graph_fingerprint=DIGEST,
        )
    with pytest.raises(ReasoningValidationError, match="traversal operator presence"):
        build_reason_result(
            graph_request,
            graph_snapshot,
            retrieval_result=graph_retrieval,
            traversal_result=None,
            index_fingerprint=None,
            graph_fingerprint=DIGEST,
        )
    with pytest.raises(ReasoningValidationError, match="index fingerprint presence"):
        build_reason_result(
            request,
            snapshot,
            retrieval_result=empty,
            traversal_result=None,
            index_fingerprint=DIGEST,
            graph_fingerprint=None,
        )


def test_authentic_result_round_trips_from_mapping_and_bytes() -> None:
    document = _result_document()
    result = parse_reason_result(document)
    assert result.as_dict() == document
    assert replay_reason_result(result) == result
    assert replay_reason_result(document) == result
    encoded = json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
    assert parse_reason_result_bytes(encoded) == result


def test_result_replay_rejects_reauthenticated_nested_retrieval_tampering() -> None:
    document = _result_document()
    retrieval = document["operator_results"]["retrieval"]
    retrieval["result_fingerprint"] = DIGEST
    request = parse_reason_request(document["request"])
    plan = build_reason_plan(request)
    execution_id = reasoning._execution_id(
        request,
        plan,
        reasoning.canonical_json(retrieval),
        None,
        None,
        None,
    )
    document["execution_id"] = execution_id
    document["answer"]["answer_id"] = f"ans_{execution_id.removeprefix('exec_')}"
    unsigned = copy.deepcopy(document)
    unsigned.pop("result_fingerprint")
    document["result_fingerprint"] = reasoning.fingerprint(unsigned)

    with pytest.raises(ReasoningReplayMismatchError, match=r"retrieval.*does not authenticate"):
        parse_reason_result(document)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: _delete(d, "answer"), "result fields are invalid"),
        (lambda d: d.update(ok=False), "not a successful"),
        (lambda d: d.update(model_execution={}), "must not contain model"),
        (lambda d: d.update(policy_id="custom"), "policy identity"),
        (lambda d: d.update(ledger_revision=DIGEST), "result and request revisions"),
        (lambda d: d.update(index_fingerprint="latest"), "index_fingerprint"),
        (lambda d: d["plan"].update(operators=["answer_compilation"]), "declared query-class"),
        (lambda d: d["operator_results"].update(extra=None), "operator_results fields"),
        (lambda d: d.update(execution_id="exec_" + "0" * 32), "execution identity"),
        (lambda d: d["pre_compression_context"].update(byte_size=1), "pre-compression"),
        (lambda d: d["post_compression_context"].update(byte_size=1), "post-compression"),
        (lambda d: d["answer"].update(text="tampered"), "does not reproduce"),
        (lambda d: d.update(result_fingerprint=DIGEST), "fingerprint does not authenticate"),
    ],
)
def test_result_replay_rejects_identity_policy_context_and_answer_tampering(
    mutate: Callable[[dict[str, Any]], None], message: str
) -> None:
    document = _result_document()
    mutate(document)
    with pytest.raises((ReasoningReplayMismatchError, ReasoningValidationError), match=message):
        parse_reason_result(document)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.update(selected_evidence=[{}]), "fields are invalid"),
        (
            lambda d: d["selected_evidence"][0].update(selected_by=[]),
            "selected_by is invalid",
        ),
        (
            lambda d: d["selected_evidence"][0].update(
                selected_by=["artifact_lookup", "artifact_lookup"]
            ),
            "must be unique",
        ),
        (
            lambda d: d["selected_evidence"][0].update(
                selected_by=["claim_derivation", "evidence_aggregation"]
            ),
            "not canonical",
        ),
        (
            lambda d: d["selected_evidence"][0].update(selected_by=["delta_computation"]),
            "outside the fixed plan",
        ),
        (lambda d: d["selected_evidence"][0].update(event_id="bad"), "event_id"),
        (lambda d: d["selected_evidence"][0].update(content=""), "content"),
        (
            lambda d: d["selected_evidence"][0].update(artifact_digest="bad"),
            "artifact_digest",
        ),
        (
            lambda d: d.update(selected_evidence=d["selected_evidence"] + d["selected_evidence"]),
            "sorted and unique",
        ),
        (lambda d: d.update(selected_evidence=[{}] * 101), "more than 100"),
    ],
)
def test_result_replay_rejects_invalid_selected_evidence(
    mutate: Callable[[dict[str, Any]], None], message: str
) -> None:
    document = _result_document()
    mutate(document)
    with pytest.raises((ReasoningReplayMismatchError, ReasoningValidationError), match=message):
        parse_reason_result(document)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("schema_version", "praxisledger.claim/v2", "unsupported schema"),
        ("object", {}, "object is invalid"),
        ("valid_from", "bad", "date-time"),
        ("valid_until", "2025-01-01T00:00:00Z", "later than valid_from"),
        ("derived_at", "2025-01-01T00:00:00Z", "cannot precede"),
        ("confidence", True, "must be a number"),
        ("confidence", 2, "between 0 and 1"),
        ("status", "retracted", "must be active"),
        ("evidence_refs", [], "must contain 1 to 256"),
        (
            "evidence_refs",
            [
                {"event_id": "evt_test", "observation_id": "obs_test"},
                {"event_id": "evt_test", "observation_id": "obs_test"},
            ],
            "must be unique",
        ),
        (
            "supersedes_claim_ids",
            ["claim_old", "claim_old"],
            "must be unique",
        ),
    ],
)
def test_result_replay_revalidates_embedded_source_claims(
    field: str, value: object, message: str
) -> None:
    document = _result_document()
    claim = _claim()
    claim[field] = value
    document["source_claims"] = [claim]
    with pytest.raises(ReasoningReplayMismatchError, match=message):
        parse_reason_result(document)


def test_result_replay_requires_sorted_unique_claim_conflict_delta_and_reference_state() -> None:
    document = _result_document()
    first = _claim("claim_z")
    second = _claim("claim_a")
    document["source_claims"] = [first, second]
    with pytest.raises(ReasoningReplayMismatchError, match="source claims"):
        parse_reason_result(document)

    conflict = {
        "left_claim_id": "claim_left",
        "right_claim_id": "claim_right",
        "effective_at": "2026-01-01T00:00:00Z",
        "evidence_refs": [{"event_id": "evt_test", "observation_id": "obs_test"}],
    }
    document = _result_document()
    document["active_conflicts"] = [conflict, conflict]
    with pytest.raises(ReasoningReplayMismatchError, match="active conflicts"):
        parse_reason_result(document)

    duplicate_refs = copy.deepcopy(conflict)
    duplicate_refs["evidence_refs"] *= 2
    document = _result_document()
    document["active_conflicts"] = [duplicate_refs]
    with pytest.raises(ReasoningReplayMismatchError, match="sorted and unique"):
        parse_reason_result(document)

    document = _result_document()
    document["active_conflicts"] = [conflict] * 101
    with pytest.raises(ReasoningResourceLimitError, match="active conflict limit"):
        parse_reason_result(document)

    document = _result_document()
    empty_refs = copy.deepcopy(conflict)
    empty_refs["evidence_refs"] = []
    document["active_conflicts"] = [empty_refs]
    with pytest.raises(ReasoningReplayMismatchError, match="at least one"):
        parse_reason_result(document)

    document = _result_document()
    too_many_refs = copy.deepcopy(conflict)
    too_many_refs["evidence_refs"] *= 257
    document["active_conflicts"] = [too_many_refs]
    with pytest.raises(ReasoningResourceLimitError, match="1 to 256"):
        parse_reason_result(document)

    delta = {
        "claim_id": "claim_old",
        "status": "unknown",
        "effective_at": "2026-01-01T00:00:00Z",
        "evidence_refs": [],
    }
    document = _result_document()
    document["lifecycle_deltas"] = [delta]
    with pytest.raises(ReasoningReplayMismatchError, match="lifecycle status"):
        parse_reason_result(document)

    delta["status"] = "retracted"
    delta["evidence_refs"] = [{"event_id": "evt_test", "observation_id": "obs_test"}]
    document["lifecycle_deltas"] = [delta, delta]
    with pytest.raises(ReasoningReplayMismatchError, match="lifecycle deltas"):
        parse_reason_result(document)

    document = _result_document()
    document["lifecycle_deltas"] = [delta] * 101
    with pytest.raises(ReasoningResourceLimitError, match="delta limit"):
        parse_reason_result(document)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("schema_version", "praxisledger.answer/v2", "answer schema"),
        ("status", "maybe", "answer status"),
        ("confidence", True, "answer confidence"),
        ("answer_id", "bad", "answer.answer_id"),
        ("compiled_at", "bad", "date-time"),
    ],
)
def test_result_replay_revalidates_answer_envelope(field: str, value: object, message: str) -> None:
    document = _result_document()
    document["answer"][field] = value
    with pytest.raises((ReasoningReplayMismatchError, ReasoningValidationError), match=message):
        parse_reason_result(document)


def test_result_byte_parser_is_bounded_duplicate_safe_and_strict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(TypeError, match="must be bytes"):
        parse_reason_result_bytes(cast(Any, "{}"))
    monkeypatch.setattr(reasoning, "MAX_REASON_RESULT_BYTES", 2)
    with pytest.raises(ReasoningResourceLimitError, match="exceeds 2"):
        parse_reason_result_bytes(b"{} ")
    monkeypatch.undo()

    with pytest.raises(ReasoningReplayMismatchError, match="not UTF-8"):
        parse_reason_result_bytes(b"\xff")
    with pytest.raises(ReasoningReplayMismatchError, match="duplicate object key"):
        parse_reason_result_bytes(b'{"ok":true,"ok":false}')
    with pytest.raises(ReasoningReplayMismatchError, match="non-JSON number"):
        parse_reason_result_bytes(b'{"value":NaN}')
    with pytest.raises(ReasoningReplayMismatchError, match="not bounded JSON"):
        parse_reason_result_bytes(b"{")
    with pytest.raises(ReasoningReplayMismatchError, match="must be an object"):
        parse_reason_result_bytes(b"[]")
    with pytest.raises(ReasoningResourceLimitError, match="nesting depth"):
        parse_reason_result_bytes(('{"x":' + "[" * 32 + "0" + "]" * 32 + "}").encode())
    with pytest.raises(ReasoningResourceLimitError, match="more than 200000"):
        reasoning._preflight_tree([None] * 200_001)


def test_failure_document_is_typed_bounded_and_only_echoes_valid_request_ids() -> None:
    assert reasoning_failure_document(
        ReasoningValidationError("invalid"), request_id="rsn_valid"
    ) == {
        "schema_version": "praxisledger.reason_result/v2",
        "ok": False,
        "request_id": "rsn_valid",
        "error": {"code": "invalid_request", "message": "invalid"},
    }
    unknown = reasoning_failure_document(RuntimeError("failed"), request_id="unsafe")
    assert unknown["error"]["code"] == "storage_failure"
    assert "request_id" not in unknown
    long = reasoning_failure_document(RuntimeError("x" * 5000))
    assert len(long["error"]["message"]) == 4096
    assert long["error"]["message"].endswith("...")


def test_rule_compiler_covers_all_non_answer_and_answer_boundaries() -> None:
    selected = (_selected(),)
    claim = _claim()
    policy = default_reason_policy()
    execution_id = "exec_" + "1" * 32

    no_evidence = reasoning._compile_answer(execution_id, _query(), (), (), (), policy)
    assert no_evidence.status == "no_evidence"
    assert no_evidence.citations == ()

    no_claim = reasoning._compile_answer(execution_id, _query(), selected, (), (), policy)
    assert no_claim.status == "abstained"
    assert no_claim.citations == (("evt_test", "obs_test", None),)

    conflict = ActiveConflict(
        "claim_left",
        "claim_right",
        "2026-01-01T00:00:00Z",
        (("evt_test", "obs_test"),),
    )
    abstained = reasoning._compile_answer(
        execution_id, _query(), selected, (claim,), (conflict,), policy
    )
    assert abstained.status == "abstained"
    assert "contradictions" in abstained.text

    low_confidence = reasoning._compile_answer(
        execution_id,
        _query(minimum_confidence=0.9),
        selected,
        (claim,),
        (),
        policy,
    )
    assert low_confidence.status == "abstained"
    assert "minimum confidence" in low_confidence.text

    unsupported = _claim(value=["not", "scalar"])
    unsupported_answer = reasoning._compile_answer(
        execution_id, _query(), selected, (unsupported,), (), policy
    )
    assert unsupported_answer.status == "abstained"
    assert "unsupported answer template" in unsupported_answer.text

    other = _claim("claim_other", value="other")
    incompatible = reasoning._compile_answer(
        execution_id, _query(), selected, (claim, other), (), policy
    )
    assert incompatible.status == "abstained"
    assert "incompatible values" in incompatible.text

    second = _claim("claim_second", predicate="capability.other")
    multiple = reasoning._compile_answer(
        execution_id, _query(), selected, (claim, second), (), policy
    )
    assert multiple.status == "abstained"
    assert "cannot compile multiple" in multiple.text

    capability = reasoning._compile_answer(
        execution_id,
        _query("capability_synthesis"),
        selected,
        (claim, second),
        (),
        policy,
    )
    assert capability.status == "answered"
    assert capability.derived_claim_ids == ("claim_second", "claim_test")

    with pytest.raises(ReasoningResourceLimitError, match="compiled answer"):
        reasoning._compile_answer(
            execution_id,
            _query(),
            selected,
            (claim,),
            (),
            replace(policy, max_answer_characters=2),
        )
    with pytest.raises(ReasoningValidationError, match="outside selected evidence"):
        reasoning._compile_answer(execution_id, _query(), (), (claim,), (), policy)
    with pytest.raises(ReasoningResourceLimitError, match="context exceeds"):
        reasoning._context_record(selected, replace(policy, max_context_bytes=2))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"entity_id": "ent_target"}, "ent_target"),
        ({"value": True}, "true"),
        ({"value": False}, "false"),
        ({"value": None}, "null"),
        ({"value": 3}, "3"),
        ({"value": 2.5}, "2.5"),
        ({"value": "ready"}, "ready"),
    ],
)
def test_claim_scalar_templates_are_explicit(value: dict[str, Any], expected: str) -> None:
    assert reasoning._claim_object_text(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"entity_id": "bad"},
        {"value": ""},
        {"value": "line\nbreak"},
        {"value": float("inf")},
        {"value": {}},
    ],
)
def test_claim_templates_reject_unbounded_or_structured_values(value: dict[str, Any]) -> None:
    with pytest.raises(ReasoningValidationError):
        reasoning._claim_object_text(value)


def test_sentence_and_record_helpers_preserve_inert_deterministic_text() -> None:
    assert reasoning._claim_sentence("ent_a", "capability.some-mode", "ready") == (
        "ent_a capability some mode ready."
    )
    assert reasoning._claim_sentence("ent_a", "status", "ready!") == "ent_a status ready!"
    evidence = SelectedEvidence("evt_test", "obs_test", "content", ("artifact_lookup",), DIGEST)
    assert evidence.citation_dict()["artifact_digest"] == DIGEST
    context = reasoning._context_record((evidence,), default_reason_policy())
    assert context.as_dict()["evidence_refs"][0]["artifact_digest"] == DIGEST
    assert reasoning.fingerprint({"b": 2, "a": 1}) == reasoning.fingerprint({"a": 1, "b": 2})


def test_low_level_closed_helpers_reject_wrong_json_shapes() -> None:
    with pytest.raises(ReasoningValidationError, match="canonical JSON"):
        parse_reason_request(cast(Any, {"unsafe": {1, 2}}))
    with pytest.raises(ReasoningReplayMismatchError, match="canonical JSON"):
        parse_reason_result(cast(Any, {"unsafe": {1, 2}}))
    with pytest.raises(ReasoningValidationError, match="must be an object"):
        reasoning._object([], "value")
    with pytest.raises(ReasoningValidationError, match="must be an array"):
        reasoning._array({}, "value")
    with pytest.raises(ReasoningValidationError, match="invalid value"):
        reasoning._pattern("bad", reasoning._EVENT_ID, "event")
    with pytest.raises(ReasoningValidationError, match="1 to 2"):
        reasoning._bounded_string("", 2, "value")
    with pytest.raises(ReasoningValidationError, match="integer between"):
        reasoning._integer(True, 1, 2, "value")
