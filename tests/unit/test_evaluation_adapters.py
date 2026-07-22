import copy
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import praxisledger.evaluation_adapters as adapters
from praxisledger.evaluation import (
    EvaluationCorpus,
    EvaluationTask,
    fingerprint_document,
    load_evaluation_corpus,
    run_evaluation_adapter,
)
from praxisledger.evaluation_adapters import (
    TREATMENTS,
    RuntimeEvaluationAdapter,
    RuntimeEvaluationError,
    RuntimeEvaluationExecutionError,
    RuntimeEvaluationIOError,
    RuntimeEvaluationProfile,
    TreatmentName,
    load_runtime_evaluation_profile,
    parse_runtime_evaluation_profile,
    runtime_evaluation_failure_document,
)
from praxisledger.ledger import Ledger

REPO_ROOT = Path(__file__).parents[2]
CORPUS_PATH = REPO_ROOT / "fixtures/evaluation/corpus-v1.json"
PROFILE_PATH = REPO_ROOT / "config/evaluation/runtime-profile-v1.json"


@pytest.fixture(scope="module")
def corpus() -> EvaluationCorpus:
    return load_evaluation_corpus(CORPUS_PATH)


@pytest.fixture(scope="module")
def profile(corpus: EvaluationCorpus) -> RuntimeEvaluationProfile:
    return load_runtime_evaluation_profile(PROFILE_PATH, corpus)


def _profile_document() -> dict[str, Any]:
    value: object = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _resign(document: dict[str, Any]) -> dict[str, Any]:
    body = dict(document)
    body.pop("profile_fingerprint", None)
    document["profile_fingerprint"] = fingerprint_document(body)
    return document


def _task(corpus: EvaluationCorpus, index: int = 0) -> EvaluationTask:
    case = corpus.cases[index]
    return EvaluationTask(
        case_id=case.case_id,
        query_id=case.query_id,
        query_class=case.query_class,
        query_document_json=case.query_document_json,
        snapshot_document_json=case.snapshot_document_json,
        snapshot_digest=case.snapshot_digest,
    )


def _tasks(corpus: EvaluationCorpus) -> tuple[EvaluationTask, ...]:
    return tuple(_task(corpus, index) for index in range(len(corpus.cases)))


def test_profile_is_corpus_bound_canonical_and_gold_free(
    corpus: EvaluationCorpus, profile: RuntimeEvaluationProfile
) -> None:
    assert profile.corpus_id == corpus.corpus_id
    assert profile.corpus_digest == corpus.digest
    assert profile.profile_fingerprint == fingerprint_document(
        {key: value for key, value in profile.as_dict().items() if key != "profile_fingerprint"}
    )
    assert [item.case_id for item in profile.cases] == [item.case_id for item in corpus.cases]
    assert profile.case("case_001").reasoning_modes == (
        "exact",
        "lexical",
        "graph",
        "temporal",
    )
    assert "expected_evidence_ids" not in profile.canonical_json
    assert "allowed_statuses" not in profile.canonical_json
    assert profile.case("case_001").as_dict()["case_id"] == "case_001"
    with pytest.raises(RuntimeEvaluationError, match="has no case"):
        profile.case("case_absent")


def test_every_fixed_treatment_executes_real_ledger_boundaries(
    tmp_path: Path, corpus: EvaluationCorpus, profile: RuntimeEvaluationProfile
) -> None:
    outcomes: dict[str, list[tuple[str, str, int, int]]] = {}
    for treatment_text in TREATMENTS:
        treatment = cast(TreatmentName, treatment_text)
        ticks = iter(range(10_000))
        with RuntimeEvaluationAdapter(
            _tasks(corpus), profile, treatment, tmp_path / treatment
        ) as adapter:
            run = run_evaluation_adapter(corpus, adapter, clock_ns=ticks.__next__)
            outcomes[treatment] = [
                (
                    item.result.case_id,
                    item.result.answer_status,
                    len(item.result.retrieved_evidence_ids),
                    len(item.result.cited_evidence_ids),
                )
                for item in run.measured_results
            ]
            identities = adapter.identities()
            assert len(identities) == len(corpus.cases)
            assert all(item.ledger_revision.startswith("sha256:") for item in identities)
            assert all(item.index_fingerprint.startswith("sha256:") for item in identities)
            assert all(item.graph_fingerprint.startswith("sha256:") for item in identities)
            if treatment == "rule-reasoning":
                assert all(item.reason_plan_fingerprint is not None for item in identities)
                assert all(item.reason_result_fingerprint is not None for item in identities)
                expected_codes = {
                    "case_001": "abstained_low_confidence",
                    "case_002": "answered_claims",
                    "case_003": "abstained_active_conflict",
                    "case_004": "answered_supersession",
                    "case_005": "no_evidence",
                    "case_006": "answered_claims",
                    "case_007": "abstained_temporal_absence",
                    "case_008": "answered_temporal_claims",
                }
                for measured in run.measured_results:
                    evidence = adapter.reason_evidence(measured.result.case_id)
                    assert evidence.case_result == measured.result
                    assert evidence.reason_result.answer_basis is not None
                    assert (
                        evidence.reason_result.answer_basis.outcome_code
                        == expected_codes[measured.result.case_id]
                    )
                assert adapter.reason_evidence("case_006").reason_result.traversal_result_json
            else:
                assert all(item.reason_plan_fingerprint is None for item in identities)
            assert adapter.treatment == treatment

    assert outcomes["snapshot-exact"][4][1:] == ("no_evidence", 0, 0)
    assert outcomes["fts5-only"][6][1:] == ("no_evidence", 0, 0)
    assert outcomes["rule-reasoning"][1][1:] == ("answered", 1, 1)
    assert outcomes["rule-reasoning"][4][1:] == ("no_evidence", 0, 0)


def test_graph_interventions_expand_and_change_temporal_conflict_outcomes(
    tmp_path: Path,
    corpus: EvaluationCorpus,
    profile: RuntimeEvaluationProfile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    traversal_requests: list[dict[str, object]] = []
    original = Ledger.traverse_graph

    def recording_traversal(ledger: Ledger, request: Any) -> Any:
        traversal_requests.append(dict(request))
        return original(ledger, request)

    monkeypatch.setattr(Ledger, "traverse_graph", recording_traversal)
    with RuntimeEvaluationAdapter(
        _tasks(corpus), profile, "graph-expansion", tmp_path / "expansion"
    ) as adapter:
        adapter.evaluate(_task(corpus, 0))
    assert traversal_requests[0]["max_depth"] == 1
    assert traversal_requests[0]["max_edges"] == 100

    with RuntimeEvaluationAdapter(
        _tasks(corpus), profile, "graph-temporal", tmp_path / "temporal"
    ) as adapter:
        temporal_conflict = adapter.evaluate(_task(corpus, 2))
        temporal_missing = adapter.evaluate(_task(corpus, 6))
    with RuntimeEvaluationAdapter(
        _tasks(corpus),
        profile,
        "graph-temporal-contradiction",
        tmp_path / "contradiction",
    ) as adapter:
        folded_conflict = adapter.evaluate(_task(corpus, 2))

    assert folded_conflict != temporal_conflict
    assert (
        folded_conflict.abstention_reason
        == "The snapshot contains unresolved active contradictions."
    )
    assert temporal_missing.abstention_reason == (
        "The snapshot has no evidence for the requested date."
    )


def test_adapter_rejects_invalid_lifecycle_and_task_changes(
    tmp_path: Path, corpus: EvaluationCorpus, profile: RuntimeEvaluationProfile
) -> None:
    with pytest.raises(RuntimeEvaluationError, match="unknown runtime treatment"):
        RuntimeEvaluationAdapter(
            _tasks(corpus), profile, cast(TreatmentName, "invented"), tmp_path / "invented"
        )

    stale_profile = replace(profile, corpus_digest="sha256:" + "f" * 64)
    with pytest.raises(RuntimeEvaluationError, match="profile instance is not authenticated"):
        RuntimeEvaluationAdapter(
            _tasks(corpus), stale_profile, "snapshot-exact", tmp_path / "stale"
        )

    with pytest.raises(RuntimeEvaluationError, match="gold-free tasks"):
        RuntimeEvaluationAdapter(cast(Any, corpus), profile, "snapshot-exact", tmp_path / "gold")

    with pytest.raises(RuntimeEvaluationError, match="profile case order"):
        RuntimeEvaluationAdapter(
            tuple(reversed(_tasks(corpus))),
            profile,
            "snapshot-exact",
            tmp_path / "reordered",
        )

    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(RuntimeEvaluationIOError, match="already exists"):
        RuntimeEvaluationAdapter(_tasks(corpus), profile, "snapshot-exact", existing)

    adapter = RuntimeEvaluationAdapter(
        _tasks(corpus), profile, "snapshot-exact", tmp_path / "closed"
    )
    task = _task(corpus)
    with pytest.raises(RuntimeEvaluationError, match="differs from its prepared"):
        adapter.evaluate(replace(task, query_id="qry_changed"))
    with pytest.raises(RuntimeEvaluationError, match="has no prepared case"):
        adapter.evaluate(replace(task, case_id="case_absent"))
    adapter.close()
    adapter.close()
    with pytest.raises(RuntimeEvaluationExecutionError, match="closed"):
        adapter.evaluate(task)


def test_adapter_wraps_unexpected_runtime_failure(
    tmp_path: Path,
    corpus: EvaluationCorpus,
    profile: RuntimeEvaluationProfile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with RuntimeEvaluationAdapter(
        _tasks(corpus), profile, "snapshot-exact", tmp_path / "runtime-failure"
    ) as adapter:
        monkeypatch.setattr(
            Ledger, "retrieve", lambda *_: (_ for _ in ()).throw(ValueError("boom"))
        )
        with pytest.raises(RuntimeEvaluationExecutionError, match="case_001") as raised:
            adapter.evaluate(_task(corpus))
    assert isinstance(raised.value.__cause__, ValueError)


def test_adapter_preserves_typed_runtime_errors_and_cleans_failed_initialization(
    tmp_path: Path,
    corpus: EvaluationCorpus,
    profile: RuntimeEvaluationProfile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with RuntimeEvaluationAdapter(
        _tasks(corpus), profile, "snapshot-exact", tmp_path / "typed-failure"
    ) as adapter:
        monkeypatch.setattr(
            Ledger,
            "retrieve",
            lambda *_: (_ for _ in ()).throw(RuntimeEvaluationError("typed")),
        )
        with pytest.raises(RuntimeEvaluationError, match="typed"):
            adapter.evaluate(_task(corpus))

    monkeypatch.setattr(
        Ledger,
        "open",
        classmethod(lambda *_: (_ for _ in ()).throw(RuntimeError("open failed"))),
    )
    with pytest.raises(RuntimeError, match="open failed"):
        RuntimeEvaluationAdapter(
            _tasks(corpus), profile, "snapshot-exact", tmp_path / "failed-initialization"
        )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (
            lambda value: value.update(schema_version="praxisledger.evaluation_runtime_profile/v2"),
            "schema_version",
        ),
        (lambda value: value.update(corpus_digest="sha256:" + "f" * 64), "corpus identity"),
        (lambda value: value["cases"].reverse(), "sorted unique"),
        (lambda value: value["cases"][0].update(entities=[]), "must not be empty"),
        (lambda value: value["cases"][0].update(exact=[]), "must not be empty"),
        (
            lambda value: value["cases"][0].update(reasoning_modes=["graph", "exact"]),
            "canonical unique",
        ),
        (
            lambda value: value["cases"][0].update(reasoning_modes=["exact", "lexical", "graph"]),
            "temporal bridge",
        ),
        (lambda value: value["cases"][0].update(lexical=None), "lexical must be an object"),
        (
            lambda value: value["cases"][0]["claims"][0].update(subject_entity_id="ent_absent"),
            "claim subject",
        ),
        (
            lambda value: value["cases"][0]["claims"][0].update(source_observation_id="obs_absent"),
            "claim source",
        ),
        (
            lambda value: value["cases"][0]["claims"][0].update(
                supersedes_claim_ids=["claim_absent"]
            ),
            "supersedes an absent",
        ),
        (
            lambda value: value["cases"][2]["conflicts"][0].update(right_claim_id="claim_absent"),
            "claim IDs must be strictly ordered",
        ),
        (
            lambda value: value["cases"][0]["exact"][0].update(id="obs_absent"),
            "neither source evidence",
        ),
        (
            lambda value: value["cases"][0]["claims"][0].update(valid_from="not-a-time"),
            "RFC 3339",
        ),
        (
            lambda value: value["projection_policy"]["limits"].update(max_edges=0),
            "projection_policy",
        ),
        (lambda value: value.update(cases=[]), "must not be empty"),
        (lambda value: value["cases"].pop(), "exactly match"),
        (
            lambda value: value["cases"][0]["claims"][0].update(object={"bad": True}),
            "must contain value or entity_id",
        ),
        (
            lambda value: value["cases"][0]["claims"][0].update(object={"entity_id": "ent_absent"}),
            "claim object is absent",
        ),
        (
            lambda value: value["cases"][0]["claims"][0].update(status="invented"),
            "accepted or candidate",
        ),
        (
            lambda value: value["cases"][3]["claims"][0].update(
                supersedes_claim_ids=["claim_eval_004_network", "claim_eval_004_network"]
            ),
            "sorted and unique",
        ),
        (
            lambda value: value["cases"][0]["exact"][0].update(kind="entity"),
            "kind must be observation",
        ),
        (
            lambda value: value["cases"][0]["lexical"].update(match="invented"),
            "match is invalid",
        ),
        (
            lambda value: value["cases"][0].update(
                lexical={"match": "all", "terms": [], "phrases": []}
            ),
            "declare a term or phrase",
        ),
        (
            lambda value: value["cases"][2]["lexical"].update(terms=["z", "a"]),
            "sorted and unique",
        ),
        (
            lambda value: value["cases"][0]["entities"][0].update(entity_id="ent_different"),
            "does not materialize every query entity",
        ),
        (
            lambda value: value["cases"][2]["conflicts"][0].update(right_claim_id="claim_zzzz"),
            "conflict refers to an absent claim",
        ),
        (
            lambda value: value["cases"][0]["claims"][0].update(confidence=True),
            "must be a number",
        ),
        (
            lambda value: value["cases"][0]["claims"][0].update(confidence=1.1),
            "between 0 and 1",
        ),
        (lambda value: value["cases"][2]["claims"].reverse(), "canonical sorted"),
        (lambda value: value["cases"][2]["exact"].reverse(), "canonical sorted"),
    ],
)
def test_profile_parser_fails_closed_on_semantic_boundaries(
    corpus: EvaluationCorpus, mutation: Any, message: str
) -> None:
    document = copy.deepcopy(_profile_document())
    mutation(document)
    _resign(document)
    with pytest.raises(RuntimeEvaluationError, match=message):
        parse_runtime_evaluation_profile(document, corpus)


def test_profile_parser_rejects_fingerprint_shape_and_file_boundaries(
    tmp_path: Path, corpus: EvaluationCorpus
) -> None:
    document = _profile_document()
    document["profile_fingerprint"] = "sha256:" + "0" * 64
    with pytest.raises(RuntimeEvaluationError, match="fingerprint does not match"):
        parse_runtime_evaluation_profile(document, corpus)
    with pytest.raises(RuntimeEvaluationError, match="corpus must be"):
        parse_runtime_evaluation_profile(document, cast(Any, object()))

    malformed = tmp_path / "malformed.json"
    malformed.write_bytes(b"\xff")
    with pytest.raises(RuntimeEvaluationError, match="UTF-8 JSON"):
        load_runtime_evaluation_profile(malformed, corpus)

    fifo = tmp_path / "profile.fifo"
    os.mkfifo(fifo)
    with pytest.raises(RuntimeEvaluationIOError, match="not a regular file"):
        load_runtime_evaluation_profile(fifo, corpus)

    missing = tmp_path / "missing.json"
    with pytest.raises(RuntimeEvaluationIOError, match="cannot load"):
        load_runtime_evaluation_profile(missing, corpus)


def test_profile_accepts_entity_valued_claim_and_rejects_oversized_file(
    tmp_path: Path,
    corpus: EvaluationCorpus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = _profile_document()
    document["cases"][0]["claims"][0]["object"] = {"entity_id": "ent_praxisledger"}
    _resign(document)
    assert parse_runtime_evaluation_profile(document, corpus).case("case_001").claims()[0][
        "object"
    ] == {"entity_id": "ent_praxisledger"}

    profile_path = tmp_path / "profile.json"
    profile_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(adapters, "_MAX_PROFILE_BYTES", 1)
    with pytest.raises(RuntimeEvaluationError, match="exceeds"):
        load_runtime_evaluation_profile(profile_path, corpus)


def test_runtime_failure_document_is_bounded_and_typed() -> None:
    error = RuntimeEvaluationError("x" * 3_000)
    document = runtime_evaluation_failure_document(error)
    error_document = cast(dict[str, object], document["error"])
    assert document["schema_version"] == "praxisledger.evaluation_runtime_failure/v1"
    assert document["ok"] is False
    assert error_document["code"] == "invalid_evaluation"
    assert len(cast(str, error_document["message"])) == 2_000
