import json
from pathlib import Path
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.protocols import Validator
from referencing import Registry, Resource

from praxisledger.contracts import SCHEMA_DRAFT, SCHEMA_NAMES, load_schema
from praxisledger.evaluation import load_evaluation_corpus
from praxisledger.evaluation_adapters import load_runtime_evaluation_profile
from praxisledger.ledger import Ledger
from praxisledger.reasoning import default_reason_policy

REPO_ROOT = Path(__file__).parents[2]
VALID_FIXTURES = tuple(sorted((REPO_ROOT / "fixtures/contracts/valid").glob("*.json")))
INVALID_FIXTURES = tuple(sorted((REPO_ROOT / "fixtures/contracts/invalid").glob("*.json")))


def _load_json(path: Path) -> dict[str, Any]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _schema_name(path: Path) -> str:
    if path.stem.startswith("entity"):
        return "entity"
    return path.stem


def _validator(name: str) -> Validator:
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema))
        for schema in (load_schema(schema_name) for schema_name in SCHEMA_NAMES)
    )
    return Draft202012Validator(
        load_schema(name), format_checker=FormatChecker(), registry=registry
    )


def test_schema_files_match_public_catalog() -> None:
    schema_files = {path.name for path in (REPO_ROOT / "schemas").glob("*.schema.json")}
    assert schema_files == {f"{name}.schema.json" for name in SCHEMA_NAMES}


@pytest.mark.parametrize("name", SCHEMA_NAMES)
def test_public_schemas_are_valid_draft_2020_12(name: str) -> None:
    schema = load_schema(name)
    version = "v2" if name.endswith("_v2") else "v1"
    public_name = name.removesuffix("_v2")

    Draft202012Validator.check_schema(schema)
    assert schema["$schema"] == SCHEMA_DRAFT
    assert schema["$id"] == (
        f"https://schemas.praxisledger.dev/{version}/{public_name}.schema.json"
    )
    assert schema["properties"]["schema_version"]["const"] == (
        f"praxisledger.{public_name}/{version}"
    )


@pytest.mark.parametrize("fixture", VALID_FIXTURES, ids=lambda path: path.stem)
def test_valid_fixtures_satisfy_their_contract(fixture: Path) -> None:
    errors = list(_validator(_schema_name(fixture)).iter_errors(_load_json(fixture)))
    assert errors == []


@pytest.mark.parametrize("fixture", INVALID_FIXTURES, ids=lambda path: path.stem)
def test_invalid_fixtures_are_rejected(fixture: Path) -> None:
    errors = list(_validator(_schema_name(fixture)).iter_errors(_load_json(fixture)))
    assert errors, f"{fixture.name} unexpectedly satisfied its schema"


def test_ingest_result_accepts_errors_and_binds_success_records_to_operations() -> None:
    validator = _validator("ingest_result")
    failure = {
        "schema_version": "praxisledger.ingest_result/v1",
        "ok": False,
        "operation": "evidence_event",
        "error": {"code": "missing_reference", "message": "artifact is absent"},
    }
    assert list(validator.iter_errors(failure)) == []

    mismatched = _load_json(REPO_ROOT / "fixtures/contracts/valid/ingest_result.json")
    mismatched["operation"] = "evidence_event"
    assert list(validator.iter_errors(mismatched))


def test_retrieval_request_requires_composite_observation_identity_and_work() -> None:
    validator = _validator("retrieval_request")
    valid = _load_json(REPO_ROOT / "fixtures/contracts/valid/retrieval_request.json")
    assert list(validator.iter_errors(valid)) == []

    missing_event = _load_json(REPO_ROOT / "fixtures/contracts/valid/retrieval_request.json")
    del missing_event["exact"][0]["event_id"]
    assert list(validator.iter_errors(missing_event))

    no_work = {
        "schema_version": "praxisledger.retrieval_request/v1",
        "request_id": "ret_no_work",
        "exact": [],
        "limit": 10,
    }
    assert list(validator.iter_errors(no_work))


@pytest.mark.parametrize(
    "name",
    (
        "graph_projection_result",
        "index_result",
        "projection_result",
        "reason_projection_result",
        "reason_result",
        "retrieval_result",
        "traversal_result",
    ),
)
def test_new_result_contracts_separate_success_from_failure(name: str) -> None:
    validator = _validator(name)
    success = _load_json(REPO_ROOT / f"fixtures/contracts/valid/{name}.json")
    assert list(validator.iter_errors(success)) == []

    invalid_mixed = dict(success)
    invalid_mixed["error"] = {"code": "storage_failure", "message": "failed"}
    assert list(validator.iter_errors(invalid_mixed))


def test_runtime_retrieval_index_and_projection_results_satisfy_contracts(
    tmp_path: Path,
) -> None:
    ingestion = REPO_ROOT / "fixtures/ingestion"
    retrieval = REPO_ROOT / "fixtures/retrieval"
    artifact = _load_json(ingestion / "artifact-v1.json")
    event = _load_json(ingestion / "evidence-event-v1.json")
    request = _load_json(retrieval / "lexical-request-v1.json")

    with Ledger.open(tmp_path / "ledger") as ledger:
        ledger.ingest_artifact(artifact, (ingestion / "artifact-v1.txt").read_bytes())
        ledger.ingest_event(event)
        index_result = ledger.rebuild_index()
        retrieval_result = ledger.retrieve(request)
        projection_result = ledger.project_markdown(
            index_result.ledger_revision, tmp_path / "evidence.md"
        )

    assert list(_validator("retrieval_request").iter_errors(request)) == []
    assert list(_validator("index_result").iter_errors(index_result.as_dict())) == []
    assert list(_validator("retrieval_result").iter_errors(retrieval_result.as_dict())) == []
    assert list(_validator("projection_result").iter_errors(projection_result.as_dict())) == []


def test_runtime_graph_policy_projection_request_and_traversal_satisfy_contracts(
    tmp_path: Path,
) -> None:
    graph = REPO_ROOT / "fixtures/graph"
    reasoning = REPO_ROOT / "fixtures/reasoning"
    policy = _load_json(graph / "projection-policy-v1.json")
    historical = _load_json(graph / "historical-request-v1.json")
    wrapper = _load_json(graph / "canonical-events-v1.json")
    reason_request = _load_json(reasoning / "fact-request-v1.json")
    events = cast(list[dict[str, object]], wrapper["events"])

    with Ledger.open(tmp_path / "ledger") as ledger:
        for event in events:
            ledger.ingest_event(event)
        projection_result = ledger.rebuild_graph(policy)
        traversal_result = ledger.traverse_graph(historical)
        reason_result = ledger.reason(reason_request)
        reason_projection = ledger.project_reasoning(
            reason_result.execution_id,
            reason_result.ledger_revision,
            "okf_v0.1",
            tmp_path / "answer-okf.md",
        )

    assert list(_validator("projection_policy").iter_errors(policy)) == []
    assert list(_validator("traversal_request").iter_errors(historical)) == []
    assert (
        list(_validator("graph_projection_result").iter_errors(projection_result.as_dict())) == []
    )
    assert list(_validator("traversal_result").iter_errors(traversal_result.as_dict())) == []
    assert list(_validator("reason_policy_v2").iter_errors(default_reason_policy().as_dict())) == []
    assert list(_validator("reason_request").iter_errors(reason_request)) == []
    assert list(_validator("reason_result_v2").iter_errors(reason_result.as_dict())) == []
    assert (
        list(_validator("reason_projection_result").iter_errors(reason_projection.as_dict())) == []
    )


def test_checked_in_runtime_profile_satisfies_schema_and_semantic_parser() -> None:
    corpus = load_evaluation_corpus(REPO_ROOT / "fixtures/evaluation/corpus-v1.json")
    profile_path = REPO_ROOT / "config/evaluation/runtime-profile-v1.json"
    profile_document = _load_json(profile_path)
    profile = load_runtime_evaluation_profile(profile_path, corpus)

    assert list(_validator("evaluation_runtime_profile").iter_errors(profile_document)) == []
    assert profile.as_dict() == profile_document
    assert profile.corpus_digest == corpus.digest
