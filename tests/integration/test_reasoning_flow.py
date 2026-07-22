import copy
import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import praxisledger.reasoning as reasoning
import praxisledger.sqlite_ledger as sqlite_module
from praxisledger.cli import main
from praxisledger.graph_projection import StaleGraphError
from praxisledger.ledger import Ledger
from praxisledger.reasoning import (
    ReasoningReplayMismatchError,
    ReasoningRevisionMismatchError,
    ReasoningStorageError,
)
from praxisledger.retrieval import RetrievalRevisionMismatchError, StaleIndexError
from praxisledger.sqlite_ledger import SQLiteLedgerRepository

REPO_ROOT = Path(__file__).parents[2]
GRAPH_FIXTURES = REPO_ROOT / "fixtures/graph"
REASON_FIXTURES = REPO_ROOT / "fixtures/reasoning"
LEDGER_REVISION = "sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df"
GRAPH_FINGERPRINT = "sha256:779e59139c8ed8e7cc66d27d0689b1b7feed8e1e6f667f5d2ccec044c245dde4"
INDEX_FINGERPRINT = "sha256:fbe50e6922536dab9670476fc21f40e1cd5c7d4723d36baa40983c86ac105115"


def _load(directory: Path, name: str) -> dict[str, Any]:
    value: object = json.loads((directory / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _events() -> list[dict[str, Any]]:
    wrapper = _load(GRAPH_FIXTURES, "canonical-events-v1.json")
    return copy.deepcopy(cast(list[dict[str, Any]], wrapper["events"]))


def _prepare(ledger: Ledger, *, index: bool = True, graph: bool = True) -> None:
    for event in _events():
        ledger.ingest_event(event)
    assert ledger.ledger_revision() == LEDGER_REVISION
    if index:
        assert ledger.rebuild_index().index_fingerprint == INDEX_FINGERPRINT
    if graph:
        receipt = ledger.rebuild_graph(_load(GRAPH_FIXTURES, "projection-policy-v1.json"))
        assert receipt.graph_fingerprint == GRAPH_FINGERPRINT


def _request(name: str) -> dict[str, Any]:
    return copy.deepcopy(_load(REASON_FIXTURES, name))


def _expect_nested_failure(
    document: dict[str, Any],
    validate: Callable[[dict[str, Any]], None],
    mutate: Callable[[dict[str, Any]], None],
    message: str,
) -> None:
    candidate = copy.deepcopy(document)
    mutate(candidate)
    with pytest.raises(reasoning.ReasoningError, match=message):
        validate(candidate)


def test_fixed_rule_plans_cover_answer_abstention_no_evidence_and_replay(
    tmp_path: Path,
) -> None:
    application = tmp_path / "ledger"
    cases = (
        (
            "fact-request-v1.json",
            "answered",
            "ent_alpha capability mode legacy.",
            0.8,
        ),
        (
            "temporal-request-v1.json",
            "abstained",
            "The selected evidence contains unresolved active contradictions.",
            0.0,
        ),
        (
            "contradiction-request-v1.json",
            "abstained",
            "The selected evidence contains unresolved active contradictions.",
            0.0,
        ),
        (
            "capability-request-v1.json",
            "answered",
            "ent_alpha capability mode legacy.",
            0.8,
        ),
        (
            "no-evidence-request-v1.json",
            "no_evidence",
            "No qualifying evidence was found.",
            0.0,
        ),
    )
    execution_ids: list[str] = []

    with Ledger.open(application) as ledger:
        _prepare(ledger)
        for name, status, text, confidence in cases:
            result = ledger.reason(_request(name))
            execution_ids.append(result.execution_id)
            assert result.answer.status == status
            assert result.answer.text == text
            assert result.answer.confidence == confidence
            assert result.plan.query_class == result.request.query.query_class
            assert result.plan.requested_modes == result.request.query.modes
            assert result.pre_compression_context == result.post_compression_context
            assert result.as_dict()["model_execution"] is None
            assert ledger.replay_reasoning(result.execution_id) == result
            assert ledger.reason(_request(name)) == result

        fact = ledger.replay_reasoning(execution_ids[0])
        assert fact.answer.citations == (("evt_graph_assertions", "obs_claim_mode_old", None),)
        assert [claim["claim_id"] for claim in fact.source_claims] == ["claim_alpha_mode_old"]
        temporal = ledger.replay_reasoning(execution_ids[1])
        assert temporal.lifecycle_deltas[0].status == "superseded"
        assert temporal.active_conflicts[0].left_claim_id == "claim_alpha_mode_new"
        assert temporal.active_conflicts[0].right_claim_id == "claim_alpha_mode_other"
        contradiction = ledger.replay_reasoning(execution_ids[2])
        assert contradiction.active_conflicts[0].left_claim_id == "claim_alpha_mode_new"
        assert contradiction.active_conflicts[0].right_claim_id == "claim_alpha_mode_other"
        no_evidence = ledger.replay_reasoning(execution_ids[4])
        assert no_evidence.selected_evidence == ()
        assert no_evidence.answer.citations == ()

        repository = cast(SQLiteLedgerRepository, ledger.repository)
        assert repository._connection.execute(
            "SELECT count(*) FROM reasoning_executions"
        ).fetchone()[0] == len(cases)

    with Ledger.open(application) as reopened:
        assert reopened.replay_reasoning(execution_ids[0]).answer.status == "answered"
        with pytest.raises(ReasoningStorageError, match="does not exist"):
            reopened.replay_reasoning("exec_" + "0" * 32)


def test_persisted_v1_traversal_capsule_replays_byte_exactly_beside_v2(
    tmp_path: Path,
) -> None:
    application = tmp_path / "ledger"
    request_document = _request("temporal-request-v1.json")

    with Ledger.open(application) as ledger:
        _prepare(ledger)
        request = reasoning.parse_reason_request(request_document)
        assert request.retrieval_request is not None
        policy_v1 = reasoning._reason_policy_v1()
        retrieval = ledger.retrieve(request.retrieval_request)
        traversal = ledger.traverse_graph(
            reasoning.traversal_request_document(request, GRAPH_FINGERPRINT, policy_v1)
        )
        v1 = reasoning.build_reason_result(
            request,
            ledger.repository.evidence_snapshot(),
            retrieval_result=retrieval,
            traversal_result=traversal,
            index_fingerprint=None,
            graph_fingerprint=GRAPH_FINGERPRINT,
            policy=policy_v1,
        )
        v1_payload = reasoning.canonical_json(v1.as_dict()).encode("utf-8")

        assert v1.as_dict()["schema_version"] == "praxisledger.reason_result/v1"
        assert v1.execution_id == "exec_8afa49d499cce8664c872c0895eb5a56"
        assert (
            v1.result_fingerprint
            == "sha256:815798b336a0985fb7f2879742b650e43ececbb47e451c4342a6c10d183f3364"
        )
        assert len(v1_payload) == 8_879
        assert (
            hashlib.sha256(v1_payload).hexdigest()
            == "38709db9ee76bae1a262a7d8efe8acd3d0dbc45d293b72ad9fa527655cc2e40c"
        )

        repository = cast(SQLiteLedgerRepository, ledger.repository)
        assert repository.schema_version == sqlite_module.CURRENT_SCHEMA_VERSION == 6
        persisted_v1, inserted = repository.persist_reason_result(v1)
        assert inserted is True
        assert persisted_v1 == v1
        row = repository._connection.execute(
            "SELECT CAST(result_json AS BLOB) FROM reasoning_executions WHERE execution_id = ?",
            (v1.execution_id,),
        ).fetchone()
        assert row is not None
        assert bytes(row[0]) == v1_payload

        v2 = ledger.reason(request_document)
        assert v2.as_dict()["schema_version"] == "praxisledger.reason_result/v2"
        assert v2.execution_id != v1.execution_id
        assert v2.result_fingerprint != v1.result_fingerprint
        assert v2.policy.policy_id != v1.policy.policy_id
        assert v2.plan.planner_version != v1.plan.planner_version
        assert v2.answer_basis is not None
        assert v1.answer_basis is None
        assert (
            repository._connection.execute("SELECT count(*) FROM reasoning_executions").fetchone()[
                0
            ]
            == 2
        )

    with Ledger.open(application) as reopened:
        replayed_v1 = reopened.replay_reasoning(v1.execution_id)
        replayed_v2 = reopened.replay_reasoning(v2.execution_id)
        assert reasoning.canonical_json(replayed_v1.as_dict()).encode("utf-8") == v1_payload
        assert replayed_v1.execution_id == v1.execution_id
        assert replayed_v1.result_fingerprint == v1.result_fingerprint
        assert replayed_v2 == v2


def test_replay_rejects_reauthenticated_nested_traversal_tampering(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _prepare(ledger)
        result = ledger.reason(_request("temporal-request-v1.json"))

    document = result.as_dict()
    traversal = document["operator_results"]["traversal"]
    assert isinstance(traversal, dict)
    traversal["result_fingerprint"] = "sha256:" + "0" * 64
    execution_id = reasoning._execution_id(
        result.request,
        result.plan,
        reasoning.canonical_json(document["operator_results"]["retrieval"]),
        reasoning.canonical_json(traversal),
        result.index_fingerprint,
        result.graph_fingerprint,
    )
    document["execution_id"] = execution_id
    document["answer"]["answer_id"] = f"ans_{execution_id.removeprefix('exec_')}"
    unsigned = copy.deepcopy(document)
    unsigned.pop("result_fingerprint")
    document["result_fingerprint"] = reasoning.fingerprint(unsigned)

    with pytest.raises(
        reasoning.ReasoningReplayMismatchError,
        match=r"traversal.*does not authenticate",
    ):
        reasoning.parse_reason_result(document)


def test_v2_replay_recomputes_answer_basis_instead_of_trusting_stored_labels(
    tmp_path: Path,
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _prepare(ledger)
        result = ledger.reason(_request("fact-request-v1.json"))

    document = result.as_dict()
    assert document["schema_version"] == "praxisledger.reason_result/v2"
    document["answer_basis"]["outcome_code"] = "no_evidence"
    unsigned = copy.deepcopy(document)
    unsigned.pop("result_fingerprint")
    document["result_fingerprint"] = reasoning.fingerprint(unsigned)

    with pytest.raises(ReasoningReplayMismatchError, match="basis does not reproduce"):
        reasoning.parse_reason_result(document)


def test_nested_operator_contracts_reject_identity_shape_and_bound_drift(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _prepare(ledger)
        temporal = ledger.reason(_request("temporal-request-v1.json"))
        capability = ledger.reason(_request("capability-request-v1.json"))
        parsed = reasoning.parse_reason_request(_request("temporal-request-v1.json"))
        assert parsed.retrieval_request is not None
        evidence = ledger.repository.evidence_snapshot()
        retrieved = ledger.retrieve(parsed.retrieval_request)
        graph_fingerprint = cast(str, temporal.graph_fingerprint)
        traversed = ledger.traverse_graph(
            reasoning.traversal_request_document(parsed, graph_fingerprint)
        )

    temporal_document = temporal.as_dict()
    retrieval = cast(dict[str, Any], temporal_document["operator_results"]["retrieval"])
    traversal = cast(dict[str, Any], temporal_document["operator_results"]["traversal"])
    capability_traversal = cast(
        dict[str, Any], capability.as_dict()["operator_results"]["traversal"]
    )

    def validate_retrieval(value: dict[str, Any]) -> None:
        reasoning._validate_retrieval_operator_result(value, temporal.request)

    retrieval_cases: tuple[tuple[Callable[[dict[str, Any]], None], str], ...] = (
        (lambda d: d.update(schema_version="praxisledger.retrieval_result/v2"), "successful v1"),
        (lambda d: d.update(request_id="ret_other"), "request identity"),
        (lambda d: d.update(ledger_revision="sha256:" + "0" * 64), "revision differs"),
        (lambda d: d.update(hits=d["hits"] * 101), "more than 100 hits"),
        (lambda d: d["hits"][0].update(rank=2), "ranks are not contiguous"),
        (lambda d: d["hits"][0]["source"].update(kind="unknown"), "source.kind"),
        (lambda d: d["hits"][0].update(chunk_ordinal=-1), "chunk_ordinal"),
        (lambda d: d["hits"][0].update(citations=[]), "citations must contain"),
        (
            lambda d: d["hits"][0].update(citations=d["hits"][0]["citations"] * 2),
            "citations must be unique",
        ),
        (lambda d: d["hits"][0].update(stages=["vector"]), "stages is invalid"),
        (lambda d: d["hits"][0].update(stages=["exact", "exact"]), "stages must be unique"),
        (lambda d: d["hits"][0].update(signals={}), "signals is invalid"),
        (lambda d: d["hits"][0].update(signals={"exact_match": True}), "must be a number"),
        (
            lambda d: d["hits"][0].update(signals={"exact_match": float("inf")}),
            "must be finite",
        ),
        (lambda d: d["hits"][0].update(signals={"exact_match": 2}), "exact_match"),
        (
            lambda d: d["hits"][0].update(source_metadata={"unknown": "value"}),
            "source_metadata fields",
        ),
    )
    for mutate, message in retrieval_cases:
        _expect_nested_failure(retrieval, validate_retrieval, mutate, message)
    with pytest.raises(reasoning.ReasoningValidationError, match="no declared request"):
        reasoning._validate_retrieval_operator_result(
            retrieval,
            replace(temporal.request, retrieval_request=None),
        )

    non_observation = copy.deepcopy(retrieval)
    hit = non_observation["hits"][0]
    hit["source_ref"] = "event:evt_graph_march"
    hit["source"] = {"kind": "event", "id": "evt_graph_march"}
    hit["chunk_ordinal"] = 0
    hit["citations"] = ["event:evt_graph_march"]
    hit["stages"] = ["lexical"]
    hit["signals"] = {"fts5_bm25": -1.5}
    hit["source_metadata"] = {"media_type": "text/plain"}
    unsigned_retrieval = copy.deepcopy(non_observation)
    unsigned_retrieval.pop("result_fingerprint")
    non_observation["result_fingerprint"] = reasoning.fingerprint(unsigned_retrieval)
    validate_retrieval(non_observation)

    def validate_temporal_traversal(value: dict[str, Any]) -> None:
        reasoning._validate_traversal_operator_result(value, temporal.request, graph_fingerprint)

    traversal_cases: tuple[tuple[Callable[[dict[str, Any]], None], str], ...] = (
        (lambda d: d.update(schema_version="praxisledger.traversal_result/v2"), "successful v1"),
        (lambda d: d.update(request_id="trav_other"), "request identity"),
        (lambda d: d.update(ledger_revision="sha256:" + "0" * 64), "revision differs"),
        (lambda d: d.update(graph_fingerprint="sha256:" + "0" * 64), "graph identity"),
        (lambda d: d.update(as_of="2026-05-02T00:00:00Z"), "as_of differs"),
        (lambda d: d.update(entities=d["entities"] * 1001), "more than 1000 entities"),
        (lambda d: d.update(entities=d["entities"] * 2), "entities must be unique"),
        (lambda d: d.update(claims=[d["claims"][0], d["claims"][0]]), "claims must be unique"),
        (lambda d: d.update(conflicts=d["conflicts"] * 2), "conflicts must be unique"),
        (
            lambda d: d["conflicts"][0].update(right_claim_id="claim_missing"),
            "absent claim",
        ),
        (lambda d: d.update(conflicts=[]), "conflict links do not match"),
        (
            lambda d: d["entities"][0]["document"].update(schema_version="praxisledger.entity/v2"),
            "document schema",
        ),
        (
            lambda d: d["entities"][0]["document"].update(aliases=["alpha", "alpha"]),
            "aliases must be unique",
        ),
        (lambda d: d["claims"][0].update(active=1), "active must be a boolean"),
        (lambda d: d["claims"][0].update(effective_status="unknown"), "effective_status"),
        (
            lambda d: d["claims"][0].update(contradicted_by_claim_ids=["claim_test"] * 1001),
            "more than 1000",
        ),
        (
            lambda d: d["claims"][0].update(contradicted_by_claim_ids=["claim_z", "claim_a"]),
            "sorted and unique",
        ),
        (lambda d: d["conflicts"][0].update(left_claim_id="claim_z"), "not canonical"),
    )
    for mutate, message in traversal_cases:
        _expect_nested_failure(traversal, validate_temporal_traversal, mutate, message)

    capability_graph = cast(str, capability.graph_fingerprint)

    def validate_capability_traversal(value: dict[str, Any]) -> None:
        reasoning._validate_traversal_operator_result(value, capability.request, capability_graph)

    edge_cases: tuple[tuple[Callable[[dict[str, Any]], None], str], ...] = (
        (lambda d: d.update(edges=[d["edges"][0], d["edges"][0]]), "edges must be unique"),
        (lambda d: d["edges"][0].update(active=1), "active must be a boolean"),
        (lambda d: d["edges"][0].update(effective_status="unknown"), "effective_status"),
        (
            lambda d: d["edges"][0]["document"].update(schema_version="praxisledger.graph_edge/v2"),
            "document schema",
        ),
        (
            lambda d: d["edges"][0]["document"].update(
                valid_until=d["edges"][0]["document"]["valid_from"]
            ),
            "validity interval",
        ),
        (lambda d: d["edges"][0]["document"].update(confidence=True), "must be a number"),
        (lambda d: d["edges"][0]["document"].update(confidence=2), "between 0 and 1"),
        (lambda d: d["edges"][0]["document"].update(status="unknown"), "status is invalid"),
        (
            lambda d: d["edges"][0]["document"].update(
                supersedes_edge_ids=["edge_test", "edge_test"]
            ),
            "supersedes_edge_ids must be unique",
        ),
        (lambda d: d["edges"][0].update(lifecycle=d["edges"][0]["lifecycle"] * 2), "more than one"),
        (
            lambda d: d["edges"][0]["lifecycle"][0].update(status="unknown"),
            "lifecycle.*status is invalid",
        ),
        (
            lambda d: d["edges"][0]["lifecycle"][0].update(replacement_id=None),
            "replacement_id is invalid",
        ),
        (
            lambda d: d["edges"][0]["lifecycle"][0].update(status="retracted"),
            "replacement_id is not allowed",
        ),
    )
    for mutate, message in edge_cases:
        _expect_nested_failure(
            capability_traversal,
            validate_capability_traversal,
            mutate,
            message,
        )

    with pytest.raises(reasoning.ReasoningValidationError, match="at least one"):
        reasoning._bounded_live_reference_pairs((), "references")
    with pytest.raises(reasoning.ReasoningResourceLimitError, match="1 to 256"):
        reasoning._bounded_live_reference_pairs(
            (("evt_test", "obs_test"),) * 257,
            "references",
        )
    with pytest.raises(reasoning.ReasoningValidationError, match="must be unique"):
        reasoning._bounded_live_reference_pairs(
            (("evt_test", "obs_test"), ("evt_test", "obs_test")),
            "references",
        )

    with pytest.raises(reasoning.ReasoningResourceLimitError, match="active conflicts"):
        reasoning._aggregate_execution(
            parsed,
            evidence.events,
            retrieved,
            traversed,
            replace(reasoning.default_reason_policy(), max_active_conflicts=0),
        )

    retrieval_selected = next(
        item
        for item in temporal.selected_evidence
        if {"artifact_lookup", "chunk_retrieval"}.intersection(item.selected_by)
    )
    with pytest.raises(reasoning.ReasoningReplayMismatchError, match="retrieval evidence"):
        reasoning._validate_operator_result_links(
            retrieval,
            traversal,
            (replace(retrieval_selected, event_id="evt_missing"),),
            (),
            (),
            (),
            temporal.request,
        )
    graph_selected = next(
        item
        for item in temporal.selected_evidence
        if "contradiction_fold" in item.selected_by
        and not {"artifact_lookup", "chunk_retrieval"}.intersection(item.selected_by)
    )
    with pytest.raises(reasoning.ReasoningReplayMismatchError, match="graph evidence"):
        reasoning._validate_operator_result_links(
            retrieval,
            traversal,
            (replace(graph_selected, observation_id="obs_missing"),),
            (),
            (),
            (),
            temporal.request,
        )

    altered_claim = copy.deepcopy(temporal.source_claims[0])
    altered_claim["confidence"] = 0.1
    with pytest.raises(reasoning.ReasoningReplayMismatchError, match="source claim"):
        reasoning._validate_operator_result_links(
            retrieval,
            traversal,
            (),
            (altered_claim,),
            (),
            temporal.lifecycle_deltas,
            temporal.request,
        )
    altered_conflict = replace(temporal.active_conflicts[0], effective_at="2026-05-02T00:00:00Z")
    with pytest.raises(reasoning.ReasoningReplayMismatchError, match="active conflict is absent"):
        reasoning._validate_operator_result_links(
            retrieval,
            traversal,
            (),
            temporal.source_claims,
            (altered_conflict,),
            temporal.lifecycle_deltas,
            temporal.request,
        )
    with pytest.raises(reasoning.ReasoningReplayMismatchError, match="conflict endpoints"):
        reasoning._validate_operator_result_links(
            retrieval,
            traversal,
            (),
            temporal.source_claims[:1],
            temporal.active_conflicts,
            temporal.lifecycle_deltas,
            temporal.request,
        )
    with pytest.raises(reasoning.ReasoningReplayMismatchError, match="lifecycle deltas"):
        reasoning._validate_operator_result_links(
            retrieval,
            traversal,
            (),
            temporal.source_claims,
            temporal.active_conflicts,
            (),
            temporal.request,
        )


def test_answer_projections_match_reviewed_markdown_and_okf_bytes(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _prepare(ledger)
        result = ledger.reason(_request("fact-request-v1.json"))

        markdown = tmp_path / "answer.md"
        markdown_receipt = ledger.project_reasoning(
            result.execution_id, LEDGER_REVISION, "markdown", markdown
        )
        assert markdown.read_bytes() == (REASON_FIXTURES / "expected-answer-v2.md").read_bytes()
        assert markdown_receipt.projection_kind == "markdown"
        assert markdown_receipt.execution_id == result.execution_id

        okf = tmp_path / "answer-okf.md"
        okf_receipt = ledger.project_reasoning(
            result.execution_id, LEDGER_REVISION, "okf_v0.1", okf
        )
        assert okf.read_bytes() == (REASON_FIXTURES / "expected-answer-okf-v2.md").read_bytes()
        assert okf_receipt.projection_kind == "okf_v0.1"
        assert okf_receipt.reason_result_fingerprint == result.result_fingerprint
        assert okf.read_text(encoding="utf-8").startswith('---\ntype: "PraxisLedger Answer"\n')


def test_replay_capsule_survives_later_evidence_and_derived_state_changes(
    tmp_path: Path,
) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        _prepare(ledger)
        original = ledger.reason(_request("fact-request-v1.json"))
        ledger.ingest_event(
            {
                "schema_version": "praxisledger.evidence_event/v1",
                "event_id": "evt_after_reasoning",
                "event_type": "note.recorded",
                "observed_at": "2026-06-01T00:00:00Z",
                "recorded_at": "2026-06-01T00:00:01Z",
                "source": {"system": "integration-test"},
                "observations": [
                    {
                        "observation_id": "obs_after_reasoning",
                        "kind": "note.recorded",
                        "body": "Later evidence cannot rewrite a stored execution capsule.",
                    }
                ],
            }
        )
        assert ledger.ledger_revision() != LEDGER_REVISION
        assert ledger.replay_reasoning(original.execution_id) == original
        receipt = ledger.project_reasoning(
            original.execution_id,
            LEDGER_REVISION,
            "markdown",
            tmp_path / "historical-answer.md",
        )
        assert receipt.ledger_revision == LEDGER_REVISION
        with pytest.raises(ReasoningRevisionMismatchError, match="current ledger"):
            ledger.reason(_request("fact-request-v1.json"))
        with pytest.raises(RetrievalRevisionMismatchError):
            ledger.retrieve(_request("capability-request-v1.json")["retrieval_request"])
        graph_request = _load(GRAPH_FIXTURES, "current-request-v1.json")
        with pytest.raises(StaleGraphError):
            ledger.traverse_graph(graph_request)


def test_reasoning_requires_declared_fresh_derived_state_without_partial_capsules(
    tmp_path: Path,
) -> None:
    with Ledger.open(tmp_path / "missing-graph") as ledger:
        _prepare(ledger, graph=False)
        with pytest.raises(ReasoningStorageError, match="graph has not been built"):
            ledger.reason(_request("fact-request-v1.json"))
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        assert (
            repository._connection.execute("SELECT count(*) FROM reasoning_executions").fetchone()[
                0
            ]
            == 0
        )

    with Ledger.open(tmp_path / "missing-index") as ledger:
        _prepare(ledger, index=False)
        with pytest.raises(StaleIndexError):
            ledger.reason(_request("capability-request-v1.json"))
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        assert (
            repository._connection.execute("SELECT count(*) FROM reasoning_executions").fetchone()[
                0
            ]
            == 0
        )


def test_reason_cli_executes_replays_projects_and_reports_typed_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        _prepare(ledger)

    reason_arguments = [
        "reason",
        "--application-directory",
        str(application),
        "--request",
        str(REASON_FIXTURES / "fact-request-v1.json"),
    ]
    assert main(reason_arguments) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == "praxisledger.reason_result/v2"
    assert result["answer"]["status"] == "answered"

    assert (
        main(
            [
                "reason",
                "--application-directory",
                str(application),
                "--replay",
                result["execution_id"],
                "--format",
                "text",
            ]
        )
        == 0
    )
    assert result["execution_id"] in capsys.readouterr().out

    output = tmp_path / "cli-answer.md"
    assert (
        main(
            [
                "project",
                "reasoning",
                "--application-directory",
                str(application),
                "--execution-id",
                result["execution_id"],
                "--ledger-revision",
                LEDGER_REVISION,
                "--kind",
                "markdown",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    projection = json.loads(capsys.readouterr().out)
    assert projection["schema_version"] == "praxisledger.reason_projection_result/v1"
    assert output.read_bytes() == (REASON_FIXTURES / "expected-answer-v2.md").read_bytes()

    invalid = tmp_path / "invalid-reason.json"
    invalid.write_text("{}", encoding="utf-8")
    reason_arguments[-1] = str(invalid)
    assert main(reason_arguments) == 3
    failure = json.loads(capsys.readouterr().err)
    assert failure["error"]["code"] == "invalid_request"

    output_exists = tmp_path / "exists.md"
    output_exists.write_text("preserve", encoding="utf-8")
    projection_arguments = [
        "project",
        "reasoning",
        "--application-directory",
        str(application),
        "--execution-id",
        result["execution_id"],
        "--ledger-revision",
        LEDGER_REVISION,
        "--kind",
        "markdown",
        "--output",
        str(output_exists),
    ]
    assert main(projection_arguments) == 4
    failure = json.loads(capsys.readouterr().err)
    assert failure["error"]["code"] == "output_exists"
    assert output_exists.read_text(encoding="utf-8") == "preserve"


def test_sqlite_reason_capsules_detect_bounded_content_and_metadata_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _prepare(ledger)
        result = ledger.reason(_request("fact-request-v1.json"))
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        row = repository._connection.execute(
            """
            SELECT query_id, result_fingerprint, result_json
            FROM reasoning_executions WHERE execution_id = ?
            """,
            (result.execution_id,),
        ).fetchone()
        assert row is not None

        with pytest.raises(ReasoningStorageError, match="32 lowercase hex"):
            repository.reasoning_result("unsafe")

        monkeypatch.setattr(sqlite_module, "MAX_REASON_RESULT_BYTES", 1)
        with pytest.raises(ReasoningStorageError, match="exceeds its bound"):
            repository.reasoning_result(result.execution_id)
        monkeypatch.undo()

        repository._connection.execute(
            "UPDATE reasoning_executions SET query_id = ? WHERE execution_id = ?",
            ("qry_corrupt", result.execution_id),
        )
        with pytest.raises(ReasoningStorageError, match="metadata does not match"):
            repository.reasoning_result(result.execution_id)
        repository._connection.execute(
            "UPDATE reasoning_executions SET query_id = ? WHERE execution_id = ?",
            (row[0], result.execution_id),
        )

        tampered = json.loads(row[2])
        tampered["answer"]["text"] = "tampered"
        repository._connection.execute(
            "UPDATE reasoning_executions SET result_json = ? WHERE execution_id = ?",
            (json.dumps(tampered, separators=(",", ":"), sort_keys=True), result.execution_id),
        )
        with pytest.raises(ReasoningReplayMismatchError, match="does not reproduce"):
            repository.reasoning_result(result.execution_id)

        repository._connection.execute(
            "UPDATE reasoning_executions SET result_json = ? WHERE execution_id = ?",
            ('{"a":1,"a":2}', result.execution_id),
        )
        with pytest.raises(ReasoningReplayMismatchError, match="duplicate object key"):
            repository.reasoning_result(result.execution_id)

        repository._connection.execute(
            """
            UPDATE reasoning_executions
            SET query_id = ?, result_fingerprint = ?, result_json = ?
            WHERE execution_id = ?
            """,
            (row[0], row[1], row[2], result.execution_id),
        )
        assert repository.reasoning_result(result.execution_id) == result


def test_reason_persistence_rechecks_revision_inside_its_transaction(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _prepare(ledger)
        result = ledger.reason(_request("fact-request-v1.json"))
        ledger.ingest_event(
            {
                "schema_version": "praxisledger.evidence_event/v1",
                "event_id": "evt_revision_race",
                "event_type": "note.recorded",
                "observed_at": "2026-06-02T00:00:00Z",
                "recorded_at": "2026-06-02T00:00:01Z",
                "source": {"system": "integration-test"},
                "observations": [
                    {
                        "observation_id": "obs_revision_race",
                        "kind": "note.recorded",
                        "body": "The prepared revision is now stale.",
                    }
                ],
            }
        )
        with pytest.raises(ReasoningRevisionMismatchError, match="current ledger"):
            ledger.repository.persist_reason_result(result)
        assert ledger.integrity_check() == ("ok",)
