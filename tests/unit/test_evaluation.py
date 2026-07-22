import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator

from praxisledger.contracts import load_schema
from praxisledger.evaluation import (
    ANSWER_STATUSES,
    CASE_KINDS,
    CORPUS_SCHEMA_VERSION,
    QUERY_CLASSES,
    REPORT_SCHEMA_VERSION,
    REPORT_SCHEMA_VERSION_V2,
    SNAPSHOT_SCHEMA_VERSION,
    CalibrationUnavailableError,
    CaseAssessment,
    CaseResult,
    ClaimAssessment,
    CorpusValidationError,
    EvaluationAdapter,
    EvaluationCase,
    EvaluationCorpus,
    EvaluationInputError,
    EvaluationRun,
    EvaluationTask,
    MeasuredCaseResult,
    ReportProvenance,
    build_evaluation_report,
    canonical_json,
    evaluate_corpus,
    evidence_metrics_at_k,
    exact_match,
    fingerprint_document,
    latency_percentiles,
    load_evaluation_corpus,
    normalize_text,
    normalized_match,
    parse_evaluation_corpus,
    parse_evaluation_report,
    run_evaluation_adapter,
)

REPO_ROOT = Path(__file__).parents[2]
CORPUS_PATH = REPO_ROOT / "fixtures/evaluation/corpus-v1.json"
CORPUS_DIGEST = "sha256:d9bff3f32fdd8ad9a714e32412098cbea126c59edac5e30292c4a22cbbbc7886"


@pytest.fixture
def corpus() -> EvaluationCorpus:
    return load_evaluation_corpus(CORPUS_PATH)


def _raw_corpus() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(CORPUS_PATH.read_text(encoding="utf-8")))


def _case(document: dict[str, Any], case_id: str) -> dict[str, Any]:
    cases = document["cases"]
    assert isinstance(cases, list)
    found = next(case for case in cases if isinstance(case, dict) and case["case_id"] == case_id)
    return cast(dict[str, Any], found)


def _perfect_results(corpus: EvaluationCorpus) -> tuple[CaseResult, ...]:
    results: list[CaseResult] = []
    for case in corpus.cases:
        status = case.allowed_statuses[0]
        answer_text = case.expected_answer_text
        if answer_text is None:
            answer_text = case.allowed_abstention_reasons[0]
        abstention_reason = None if status == "answered" else case.allowed_abstention_reasons[0]
        results.append(
            CaseResult(
                case_id=case.case_id,
                retrieved_evidence_ids=case.expected_evidence_ids,
                answer_status=status,
                answer_text=answer_text,
                abstention_reason=abstention_reason,
                cited_evidence_ids=(case.expected_evidence_ids if case.required_citations else ()),
                confidence=(0.0 if status == "no_evidence" else 0.8),
            )
        )
    return tuple(results)


def _claim_id(case_id: str) -> str:
    return f"claim_{case_id.removeprefix('case_')}"


def _perfect_assessments(
    corpus: EvaluationCorpus,
    *,
    labeled: bool,
    results: tuple[CaseResult, ...] | list[CaseResult] | None = None,
) -> tuple[CaseAssessment, ...]:
    result_by_case = {
        result.case_id: result
        for result in (_perfect_results(corpus) if results is None else tuple(results))
    }
    return tuple(
        CaseAssessment(
            case_id=case.case_id,
            claim=(
                ClaimAssessment(
                    claim_id=_claim_id(case.case_id),
                    claim_text=result_by_case[case.case_id].answer_text,
                    supported=True,
                )
                if result_by_case[case.case_id].answer_status == "answered"
                else None
            ),
            temporal_correct=(True if case.evaluate_temporal_correctness else None),
            contradiction_correct=(True if case.evaluate_contradiction_correctness else None),
            correct=(
                True
                if labeled and result_by_case[case.case_id].answer_status == "answered"
                else None
            ),
        )
        for case in corpus.cases
    )


def _measured_run(
    corpus: EvaluationCorpus,
    results: tuple[CaseResult, ...] | list[CaseResult] | None = None,
) -> EvaluationRun:
    actual_results = _perfect_results(corpus) if results is None else tuple(results)
    return EvaluationRun(
        adapter_name="static-fixture",
        adapter_version="v1",
        measured_results=tuple(
            MeasuredCaseResult(result=result, latency_ms=float(index))
            for index, result in enumerate(actual_results, start=1)
        ),
    )


class _StaticAdapter:
    name = "static-fixture"
    version = "v1"

    def __init__(self, results: tuple[CaseResult, ...]) -> None:
        self._results = {result.case_id: result for result in results}
        self.tasks: list[EvaluationTask] = []

    def evaluate(self, task: EvaluationTask) -> CaseResult:
        self.tasks.append(task)
        return self._results[task.case_id]


def _task(case: EvaluationCase) -> EvaluationTask:
    return EvaluationTask(
        case_id=case.case_id,
        query_id=case.query_id,
        query_class=case.query_class,
        query_document_json=case.query_document_json,
        snapshot_document_json=case.snapshot_document_json,
        snapshot_digest=case.snapshot_digest,
    )


def _run_adapter(adapter: EvaluationAdapter, task: EvaluationTask) -> CaseResult:
    return adapter.evaluate(task)


def test_frozen_corpus_validates_without_a_retriever(corpus: EvaluationCorpus) -> None:
    assert _raw_corpus()["schema_version"] == CORPUS_SCHEMA_VERSION
    assert corpus.corpus_id == "praxisledger-alpha-v1"
    assert corpus.digest == CORPUS_DIGEST
    assert tuple(case.case_id for case in corpus.cases) == tuple(
        sorted(case.case_id for case in corpus.cases)
    )
    assert {case.query_class for case in corpus.cases} == set(QUERY_CLASSES)
    assert {case.case_kind for case in corpus.cases} == set(CASE_KINDS)
    assert set(ANSWER_STATUSES) >= {
        status for case in corpus.cases for status in case.allowed_statuses
    }
    assert corpus.as_dict() == _raw_corpus()

    query_validator = Draft202012Validator(load_schema("query"))
    for case in corpus.cases:
        query_validator.validate(case.query_document())
        snapshot = case.snapshot_document()
        assert snapshot["schema_version"] == SNAPSHOT_SCHEMA_VERSION
        snapshot_body = {
            "evidence": snapshot["evidence"],
            "schema_version": snapshot["schema_version"],
        }
        assert fingerprint_document(snapshot_body) == case.snapshot_digest

    reparsed = parse_evaluation_corpus(corpus.as_dict())
    assert reparsed == corpus
    assert canonical_json({"b": 2, "a": 1}) == '{"a":1,"b":2}'

    results = _perfect_results(corpus)
    assert _run_adapter(_StaticAdapter(results), _task(corpus.cases[0])) == results[0]


def test_load_corpus_wraps_missing_and_invalid_json(tmp_path: Path) -> None:
    with pytest.raises(CorpusValidationError, match="cannot load"):
        load_evaluation_corpus(tmp_path / "missing.json")

    invalid = tmp_path / "invalid.json"
    invalid.write_text("{not-json", encoding="utf-8")
    with pytest.raises(CorpusValidationError, match="cannot load"):
        load_evaluation_corpus(invalid)

    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b" " * ((4 * 1024 * 1024) + 1))
    with pytest.raises(CorpusValidationError, match=r"exceeds .* bytes"):
        load_evaluation_corpus(oversized)


def test_corpus_enforces_case_snapshot_query_and_expected_bounds() -> None:
    document = copy.deepcopy(_raw_corpus())
    document["cases"] = [None] * 1001
    with pytest.raises(CorpusValidationError, match="at most 1000 cases"):
        parse_evaluation_corpus(document)

    document = copy.deepcopy(_raw_corpus())
    snapshot = _case(document, "case_002")["snapshot"]
    assert isinstance(snapshot, dict)
    snapshot["evidence"] = [None] * 10001
    with pytest.raises(CorpusValidationError, match="at most 10000 records"):
        parse_evaluation_corpus(document)

    document = copy.deepcopy(_raw_corpus())
    query = _case(document, "case_002")["query"]
    assert isinstance(query, dict)
    query["entity_ids"] = [f"ent_bound_{index}" for index in range(101)]
    with pytest.raises(CorpusValidationError, match="at most 100 values"):
        parse_evaluation_corpus(document)

    document = copy.deepcopy(_raw_corpus())
    query = _case(document, "case_004")["query"]
    assert isinstance(query, dict)
    retrieval = query["retrieval"]
    assert isinstance(retrieval, dict)
    retrieval["limit"] = 1
    with pytest.raises(CorpusValidationError, match="must not exceed retrieval limit 1"):
        parse_evaluation_corpus(document)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("root_type", "corpus must be an object"),
        ("root_missing", "invalid keys"),
        ("root_extra", "invalid keys"),
        ("schema", "schema_version must be"),
        ("corpus_id", "corpus.corpus_id has invalid format"),
        ("empty_cases", "must not be empty"),
        ("case_id", "case_id has invalid format"),
        ("case_kind", "case_kind must be one of"),
        ("case_extra", "invalid keys"),
        ("case_order", "case IDs must be sorted"),
        ("query_duplicate", "query IDs must be unique"),
        ("kind_coverage", "case-kind coverage"),
        ("class_coverage", "capability_synthesis.*exact coverage"),
        ("temporal_kind", "incompatible with"),
        ("contradiction_kind", "incompatible with"),
    ],
)
def test_corpus_rejects_root_case_and_coverage_drift(mutation: str, message: str) -> None:
    document = copy.deepcopy(_raw_corpus())
    if mutation == "root_type":
        candidate: object = []
    else:
        candidate = document
        cases = document["cases"]
        assert isinstance(cases, list)
        if mutation == "root_missing":
            document.pop("corpus_id")
        elif mutation == "root_extra":
            document["unexpected"] = True
        elif mutation == "schema":
            document["schema_version"] = "future"
        elif mutation == "corpus_id":
            document["corpus_id"] = "Not Valid"
        elif mutation == "empty_cases":
            document["cases"] = []
        elif mutation == "case_id":
            cases[0]["case_id"] = "bad"  # type: ignore[index]
        elif mutation == "case_kind":
            cases[0]["case_kind"] = "bad"  # type: ignore[index]
        elif mutation == "case_extra":
            cases[0]["unexpected"] = True  # type: ignore[index]
        elif mutation == "case_order":
            cases.reverse()
        elif mutation == "query_duplicate":
            cases[1]["query"]["query_id"] = cases[0]["query"]["query_id"]  # type: ignore[index]
        elif mutation == "kind_coverage":
            document["cases"] = [
                case
                for case in cases
                if case["case_id"] != "case_005"  # type: ignore[index]
            ]
        elif mutation == "class_coverage":
            document["cases"] = [
                case
                for case in cases
                if case["case_id"] != "case_001"  # type: ignore[index]
            ]
        elif mutation == "temporal_kind":
            _case(document, "case_006")["case_kind"] = "temporal"
        elif mutation == "contradiction_kind":
            _case(document, "case_006")["case_kind"] = "contradiction"

    with pytest.raises(CorpusValidationError, match=message):
        parse_evaluation_corpus(candidate)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("query_type", "query must be an object"),
        ("query_keys", "query has invalid keys"),
        ("query_schema", "query.schema_version must be"),
        ("query_id", "query.query_id has invalid format"),
        ("query_text", "query.query_text length"),
        ("query_class", "query.query_class must be one of"),
        ("as_of", "explicit UTC timestamp"),
        ("entity_id", "query.entity_ids has invalid format"),
        ("entity_duplicate", "entity_ids must contain unique"),
        ("confidence", "minimum_confidence must be a number"),
        ("retrieval_type", "retrieval must be an object"),
        ("retrieval_keys", "retrieval has invalid keys"),
        ("modes_empty", "modes must not be empty"),
        ("modes_duplicate", "modes must contain unique"),
        ("mode_invalid", "modes must be one of"),
        ("limit", "limit must be an integer"),
    ],
)
def test_corpus_rejects_invalid_query_envelopes(mutation: str, message: str) -> None:
    document = copy.deepcopy(_raw_corpus())
    case = _case(document, "case_002")
    query = case["query"]
    assert isinstance(query, dict)
    retrieval = query["retrieval"]
    assert isinstance(retrieval, dict)

    if mutation == "query_type":
        case["query"] = []
    elif mutation == "query_keys":
        query["unexpected"] = True
    elif mutation == "query_schema":
        query["schema_version"] = "future"
    elif mutation == "query_id":
        query["query_id"] = "bad"
    elif mutation == "query_text":
        query["query_text"] = ""
    elif mutation == "query_class":
        query["query_class"] = "bad"
    elif mutation == "as_of":
        query["as_of"] = "2026-07-20T12:00:00+01:00"
    elif mutation == "entity_id":
        query["entity_ids"] = ["bad"]
    elif mutation == "entity_duplicate":
        query["entity_ids"] = ["ent_praxisledger", "ent_praxisledger"]
    elif mutation == "confidence":
        query["minimum_confidence"] = True
    elif mutation == "retrieval_type":
        query["retrieval"] = []
    elif mutation == "retrieval_keys":
        retrieval["unexpected"] = True
    elif mutation == "modes_empty":
        retrieval["modes"] = []
    elif mutation == "modes_duplicate":
        retrieval["modes"] = ["exact", "exact"]
    elif mutation == "mode_invalid":
        retrieval["modes"] = ["vector"]
    elif mutation == "limit":
        retrieval["limit"] = True

    with pytest.raises(CorpusValidationError, match=message):
        parse_evaluation_corpus(document)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("snapshot_type", "snapshot must be an object"),
        ("snapshot_keys", "snapshot has invalid keys"),
        ("snapshot_schema", "snapshot.schema_version must be"),
        ("digest_format", "snapshot.digest has invalid format"),
        ("digest_mismatch", "digest mismatch"),
        ("evidence_type", "evidence must be an array"),
        ("evidence_keys", r"evidence\[0\] has invalid keys"),
        ("event_id", "event_id has invalid format"),
        ("observation_id", "observation_id has invalid format"),
        ("observed_at", "explicit UTC timestamp"),
        ("valid_until", "valid UTC timestamp"),
        ("valid_interval", "must be later than observed_at"),
        ("body", "body must contain 1 to 100000"),
        ("status", "status must be one of"),
        ("label_type", "labels must be a string"),
        ("labels_duplicate", "labels must contain unique"),
        ("labels_order", "labels must be sorted"),
        ("evidence_order", "evidence IDs must be sorted"),
    ],
)
def test_corpus_rejects_invalid_snapshots(mutation: str, message: str) -> None:
    document = copy.deepcopy(_raw_corpus())
    case_id = "case_004" if mutation in {"evidence_order", "valid_interval"} else "case_006"
    case = _case(document, case_id)
    snapshot = case["snapshot"]
    assert isinstance(snapshot, dict)
    evidence = snapshot["evidence"]
    assert isinstance(evidence, list)
    record = evidence[0]
    assert isinstance(record, dict)

    if mutation == "snapshot_type":
        case["snapshot"] = []
    elif mutation == "snapshot_keys":
        snapshot["unexpected"] = True
    elif mutation == "snapshot_schema":
        snapshot["schema_version"] = "future"
    elif mutation == "digest_format":
        snapshot["digest"] = "bad"
    elif mutation == "digest_mismatch":
        snapshot["digest"] = "sha256:" + ("a" * 64)
    elif mutation == "evidence_type":
        snapshot["evidence"] = {}
    elif mutation == "evidence_keys":
        record["unexpected"] = True
    elif mutation == "event_id":
        record["event_id"] = "bad"
    elif mutation == "observation_id":
        record["observation_id"] = "bad"
    elif mutation == "observed_at":
        record["observed_at"] = "2026-07-20"
    elif mutation == "valid_until":
        record["valid_until"] = "not-a-dateZ"
    elif mutation == "valid_interval":
        record = evidence[1]
        assert isinstance(record, dict)
        record["valid_until"] = "2026-07-18T08:00:00Z"
    elif mutation == "body":
        record["body"] = ""
    elif mutation == "status":
        record["status"] = "bad"
    elif mutation == "label_type":
        record["labels"] = [1]
    elif mutation == "labels_duplicate":
        record["labels"] = ["fact", "fact"]
    elif mutation == "labels_order":
        record["labels"] = ["positive", "fact"]
    elif mutation == "evidence_order":
        evidence.reverse()

    with pytest.raises(CorpusValidationError, match=message):
        parse_evaluation_corpus(document)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("expected_type", "expected must be an object"),
        ("expected_keys", "expected has invalid keys"),
        ("reference_type", "evidence_ids must be an object"),
        ("reference_keys", "evidence_ids has invalid keys"),
        ("reference_unknown", "absent from snapshot"),
        ("reference_order", "evidence_ids must be sorted"),
        ("statuses_empty", "allowed_statuses must not be empty"),
        ("status_invalid", "allowed_statuses must be one of"),
        ("answer_type", "answer_text must be a string"),
        ("answer_empty", "answer_text must contain 1 to 10000"),
        ("abstention_mismatch", "must accompany non-answered statuses only"),
        ("abstention_order", "allowed_abstention_reasons must be sorted"),
        ("failure_invalid", "failure_labels must be one of"),
        ("failure_duplicate", "failure_labels must contain unique"),
        ("required_type", "required_citations must be a boolean"),
        ("required_without_evidence", "needs expected evidence"),
        ("temporal_flag", "must match temporal_state applicability"),
        ("contradiction_flag", "must match contradiction applicability"),
    ],
)
def test_corpus_rejects_invalid_expected_outcomes(mutation: str, message: str) -> None:
    document = copy.deepcopy(_raw_corpus())
    case_id = "case_004" if mutation == "reference_order" else "case_006"
    case = _case(document, case_id)
    expected = case["expected"]
    assert isinstance(expected, dict)

    if mutation == "expected_type":
        case["expected"] = []
    elif mutation == "expected_keys":
        expected["unexpected"] = True
    elif mutation == "reference_type":
        expected["evidence_ids"] = [[]]
    elif mutation == "reference_keys":
        expected["evidence_ids"][0]["unexpected"] = True  # type: ignore[index]
    elif mutation == "reference_unknown":
        expected["evidence_ids"] = [{"event_id": "evt_unknown", "observation_id": "obs_unknown"}]
    elif mutation == "reference_order":
        expected["evidence_ids"].reverse()  # type: ignore[union-attr]
    elif mutation == "statuses_empty":
        expected["allowed_statuses"] = []
    elif mutation == "status_invalid":
        expected["allowed_statuses"] = ["bad"]
    elif mutation == "answer_type":
        expected["answer_text"] = 1
    elif mutation == "answer_empty":
        expected["answer_text"] = ""
    elif mutation == "abstention_mismatch":
        expected["allowed_abstention_reasons"] = ["Not allowed here."]
    elif mutation == "abstention_order":
        expected["allowed_statuses"] = ["abstained"]
        expected["answer_text"] = None
        expected["allowed_abstention_reasons"] = ["Zulu", "Alpha"]
        expected["required_citations"] = False
    elif mutation == "failure_invalid":
        expected["failure_labels"] = ["bad"]
    elif mutation == "failure_duplicate":
        expected["failure_labels"] = ["citation_error", "citation_error"]
    elif mutation == "required_type":
        expected["required_citations"] = 1
    elif mutation == "required_without_evidence":
        negative = _case(document, "case_005")["expected"]
        assert isinstance(negative, dict)
        negative["required_citations"] = True
    elif mutation == "temporal_flag":
        expected["evaluate_temporal_correctness"] = True
    elif mutation == "contradiction_flag":
        expected["evaluate_contradiction_correctness"] = True

    with pytest.raises(CorpusValidationError, match=message):
        parse_evaluation_corpus(document)


@pytest.mark.parametrize(
    ("case_id", "mutation", "message"),
    [
        ("case_006", "missing_answer", "positive cases require"),
        ("case_006", "missing_evidence", "positive cases require"),
        ("case_006", "missing_citations", "positive cases require"),
        ("case_005", "negative_evidence", "negative cases require"),
        ("case_001", "abstention_answer", "abstention cases require"),
        ("case_008", "failure_labels", "exactly match"),
    ],
)
def test_corpus_binds_case_kinds_to_semantic_outcomes(
    case_id: str, mutation: str, message: str
) -> None:
    document = copy.deepcopy(_raw_corpus())
    expected = _case(document, case_id)["expected"]
    assert isinstance(expected, dict)

    if mutation == "missing_answer":
        expected["answer_text"] = None
    elif mutation == "missing_evidence":
        expected["evidence_ids"] = []
        expected["required_citations"] = False
        expected["failure_labels"] = ["citation_error", "unsupported_claim"]
    elif mutation == "missing_citations":
        expected["required_citations"] = False
    elif mutation == "negative_evidence":
        expected["evidence_ids"] = [
            {"event_id": "evt_fact_storage", "observation_id": "obs_fact_storage"}
        ]
        expected["failure_labels"] = [
            "citation_error",
            "incorrect_abstention",
            "missed_evidence",
            "unsupported_claim",
        ]
    elif mutation == "abstention_answer":
        expected["answer_text"] = "Unsupported answer"
    elif mutation == "failure_labels":
        expected["failure_labels"].remove("missed_evidence")

    with pytest.raises(CorpusValidationError, match=message):
        parse_evaluation_corpus(document)


def test_standalone_metric_primitives_cover_positive_and_negative_cases() -> None:
    one = "evt_one#obs_one"
    two = "evt_two#obs_two"
    three = "evt_three#obs_three"
    metrics = evidence_metrics_at_k((one, three, two), (one, two), k=2)
    assert metrics.precision_at_k == 0.5
    assert metrics.recall_at_k == 0.5
    assert evidence_metrics_at_k((), (), k=5).precision_at_k == 1.0
    assert evidence_metrics_at_k((), (), k=5).recall_at_k is None
    assert evidence_metrics_at_k((one,), (), k=5).precision_at_k == 0.0

    with pytest.raises(EvaluationInputError, match="positive integer"):
        evidence_metrics_at_k((), (), k=True)
    with pytest.raises(EvaluationInputError, match="sequence of evidence IDs"):
        evidence_metrics_at_k("evt_one#obs_one", (), k=1)
    with pytest.raises(EvaluationInputError, match="invalid evidence ID"):
        evidence_metrics_at_k(("bad",), (), k=1)
    with pytest.raises(EvaluationInputError, match="duplicates"):
        evidence_metrics_at_k((one, one), (), k=2)
    with pytest.raises(EvaluationInputError, match="at most 100"):
        evidence_metrics_at_k(
            tuple(f"evt_bound_{index}#obs_bound_{index}" for index in range(101)),
            (),
            k=100,
        )

    assert exact_match("same", "same") == 1.0
    assert exact_match("Same", "same") == 0.0
    assert normalize_text("  Café—READY! ") == "café ready"
    assert normalized_match("SQLite, READY", "sqlite ready") == 1.0
    with pytest.raises(TypeError, match="must be strings"):
        exact_match(cast(Any, 1), "one")
    with pytest.raises(TypeError, match="must be a string"):
        normalize_text(cast(Any, 1))


def test_latency_percentiles_are_deterministic_and_bounded() -> None:
    summary = latency_percentiles((4.0, 1.0, 3.0, 2.0))
    assert summary.count == 4
    assert summary.p50_ms == 2.5
    assert summary.p95_ms == pytest.approx(3.85)
    assert latency_percentiles((7.0,)).p95_ms == 7.0

    for invalid in ((), (-1.0,), (float("nan"),), (True,)):
        with pytest.raises(EvaluationInputError):
            latency_percentiles(invalid)
    with pytest.raises(EvaluationInputError, match="at most 1000"):
        latency_percentiles((1.0,) * 1001)


def test_adapter_harness_measures_latency_outside_treatment_output(
    corpus: EvaluationCorpus,
) -> None:
    results = _perfect_results(corpus)
    ticks = iter(
        tick
        for index in range(len(corpus.cases))
        for tick in (index * 2_000_000, index * 2_000_000 + 1_250_000)
    )

    adapter = _StaticAdapter(results)
    run = run_evaluation_adapter(corpus, adapter, clock_ns=lambda: next(ticks))

    assert run.adapter_name == "static-fixture"
    assert run.adapter_version == "v1"
    assert [measured.latency_ms for measured in run.measured_results] == [1.25] * 8
    assert not hasattr(run.measured_results[0].result, "latency_ms")
    assert not hasattr(run.measured_results[0].result, "correct")
    assert len(adapter.tasks) == len(corpus.cases)
    assert all(isinstance(task, EvaluationTask) for task in adapter.tasks)
    assert not hasattr(adapter.tasks[0], "expected_evidence_ids")
    assert not hasattr(adapter.tasks[0], "expected_answer_text")
    assert not hasattr(adapter.tasks[0], "allowed_statuses")
    assert not hasattr(adapter.tasks[0], "failure_labels")
    assert adapter.tasks[0].query_document()["query_id"] == adapter.tasks[0].query_id
    assert adapter.tasks[0].snapshot_document()["digest"] == adapter.tasks[0].snapshot_digest


def test_adapter_visible_identifiers_and_labels_are_direction_opaque(
    corpus: EvaluationCorpus,
) -> None:
    direction_markers = ("positive", "negative", "abstention", "expected", "failure")

    for case in corpus.cases:
        task = _task(case)
        snapshot = task.snapshot_document()
        evidence = cast(list[dict[str, Any]], snapshot["evidence"])
        visible_metadata = [
            task.case_id,
            task.query_id,
            *(label for record in evidence for label in cast(list[str], record["labels"])),
        ]

        assert task.case_id.removeprefix("case_").isdigit()
        assert task.query_id.removeprefix("qry_eval_").isdigit()
        assert all(
            marker not in value.casefold()
            for value in visible_metadata
            for marker in direction_markers
        )


def test_adapter_harness_rejects_unversioned_or_non_monotonic_execution(
    corpus: EvaluationCorpus,
) -> None:
    results = _perfect_results(corpus)
    adapter = _StaticAdapter(results)
    adapter.version = ""
    with pytest.raises(EvaluationInputError, match=r"adapter\.version"):
        run_evaluation_adapter(corpus, adapter)

    adapter.version = "v1"
    backwards = iter((2, 1))
    with pytest.raises(EvaluationInputError, match="must not move backwards"):
        run_evaluation_adapter(corpus, adapter, clock_ns=lambda: next(backwards))

    with pytest.raises(EvaluationInputError, match="nanosecond tick"):
        run_evaluation_adapter(corpus, adapter, clock_ns=lambda: True)
    with pytest.raises(EvaluationInputError, match="corpus must be"):
        run_evaluation_adapter(cast(Any, object()), adapter)
    with pytest.raises(EvaluationInputError, match="clock_ns must be callable"):
        run_evaluation_adapter(corpus, adapter, clock_ns=cast(Any, 1))


@pytest.mark.parametrize(
    "case_id",
    [
        "case_002",
        "case_004",
        "case_006",
        "case_008",
    ],
)
def test_false_abstention_on_answered_gold_is_reported_not_rejected(
    corpus: EvaluationCorpus, case_id: str
) -> None:
    results = list(_perfect_results(corpus))
    index = next(index for index, result in enumerate(results) if result.case_id == case_id)
    results[index] = replace(
        results[index],
        answer_status="abstained",
        answer_text="The treatment declined to answer.",
        abstention_reason="The treatment declined to answer.",
        cited_evidence_ids=(),
        confidence=0.2,
    )
    assessments = _perfect_assessments(corpus, labeled=False, results=results)

    report = build_evaluation_report(
        corpus,
        _measured_run(corpus, results),
        assessments,
        _provenance(),
    )

    assert "incorrect_abstention" in report.case_outcomes[index].realized_failure_labels


def test_evaluate_corpus_computes_required_metrics(corpus: EvaluationCorpus) -> None:
    results = list(_perfect_results(corpus))
    capability = next(index for index, result in enumerate(results) if result.case_id == "case_002")
    fact = next(index for index, result in enumerate(results) if result.case_id == "case_006")
    results[0] = replace(results[0], abstention_reason="An unsupported reason.")
    results[capability] = replace(
        results[capability],
        retrieved_evidence_ids=(),
        cited_evidence_ids=results[capability].cited_evidence_ids,
    )
    results[fact] = replace(results[fact], answer_text=" sqlite IS the MVP database baseline! ")
    assessments = list(_perfect_assessments(corpus, labeled=False, results=results))
    capability_claim = assessments[capability].claim
    assert capability_claim is not None
    assessments[capability] = replace(
        assessments[capability],
        claim=replace(capability_claim, supported=False),
    )
    contradiction = next(
        index for index, result in enumerate(results) if result.case_id == "case_004"
    )
    temporal = next(index for index, result in enumerate(results) if result.case_id == "case_008")
    assessments[contradiction] = replace(assessments[contradiction], contradiction_correct=False)
    assessments[temporal] = replace(assessments[temporal], temporal_correct=False)

    metrics = evaluate_corpus(corpus, _measured_run(corpus, results), assessments, k=10)

    assert metrics.case_count == 8
    assert metrics.cutoff_k == 10
    assert metrics.evidence_precision_at_k == pytest.approx(7 / 8)
    assert metrics.evidence_recall_at_k == pytest.approx(5 / 6)
    assert metrics.exact_match_rate == 0.75
    assert metrics.normalized_match_rate == 1.0
    assert metrics.unsupported_claim_rate == 0.25
    assert metrics.temporal_correctness_rate == 0.5
    assert metrics.contradiction_correctness_rate == 0.5
    assert metrics.abstention_correctness_rate == 0.75
    assert metrics.citation_integrity_rate == pytest.approx(7 / 8)
    assert metrics.latency.p50_ms == 4.5
    assert metrics.latency.p95_ms == pytest.approx(7.65)
    assert metrics.brier_score is None
    assert metrics.calibration_case_count == 0
    assert metrics.confidence_accuracy_gap is None
    assert metrics.reliability_bins is None


def test_calibration_requires_labels_and_groups_reliability_by_query_class(
    corpus: EvaluationCorpus,
) -> None:
    with pytest.raises(CalibrationUnavailableError, match="every answered result"):
        evaluate_corpus(
            corpus,
            _measured_run(corpus),
            _perfect_assessments(corpus, labeled=False),
            include_calibration=True,
        )

    metrics = evaluate_corpus(
        corpus,
        _measured_run(corpus),
        _perfect_assessments(corpus, labeled=True),
        include_calibration=True,
    )
    assert metrics.brier_score == pytest.approx(0.04)
    assert metrics.calibration_case_count == 4
    assert metrics.confidence_accuracy_gap == pytest.approx(0.2)
    assert metrics.reliability_bins is not None
    assert [item.query_class for item in metrics.reliability_bins] == list(QUERY_CLASSES)
    assert all(item.count == 1 for item in metrics.reliability_bins)
    assert all(item.lower_bound == 0.8 for item in metrics.reliability_bins)
    assert all(item.upper_bound == 1.0 for item in metrics.reliability_bins)
    assert all(item.observed_accuracy == 1.0 for item in metrics.reliability_bins)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("missing", "results must match"),
        ("unexpected", "results must match"),
        ("duplicate", "duplicate result"),
        ("wrong_type", "MeasuredCaseResult instances"),
        ("run_many", "measured_results must contain at most"),
        ("run_sequence", "measured_results must be an immutable tuple"),
        ("retrieved_bad", "invalid evidence ID"),
        ("retrieved_sequence", "immutable tuples"),
        ("retrieved_duplicate", "must not contain duplicates"),
        ("retrieved_many", "retrieved evidence must contain at most 100"),
        ("retrieved_limit", "exceeds query limit"),
        ("cited_many", "cited evidence must contain at most 100"),
        ("status", "invalid answer status"),
        ("answered_citations_missing", "must contain at least one value when answered"),
        ("no_evidence_citations", "must be empty when status is no_evidence"),
        ("answer", "answer_text must contain"),
        ("abstention_missing", "abstention_reason must contain"),
        ("abstention_extra", "abstention_reason must be null"),
        ("claim_type", "must bind one claim"),
        ("claim_id", "claim_id must be"),
        ("claim_text", "claim_text must equal"),
        ("claim_supported", "supported must be a boolean"),
        ("claim_missing", "must bind one claim"),
        ("claim_extra", "must not bind a claim"),
        ("confidence", "confidence must be a number"),
        ("confidence_overflow", "confidence must be a number"),
        ("confidence_negative_zero", "confidence must be a number"),
        ("no_evidence_confidence", "must be 0"),
        ("latency", "latency must be a finite"),
        ("latency_overflow", "latency must be a finite"),
        ("latency_negative_zero", "latency must be a finite"),
        ("correct", "correct must be boolean"),
        ("correct_nonanswered", "correct must be null"),
        ("temporal_missing", "temporal_correct must be a boolean"),
        ("temporal_extra", "temporal_correct must be null"),
        ("contradiction_missing", "contradiction_correct must be a boolean"),
        ("assessment_missing", "assessments must match"),
        ("assessment_duplicate", "duplicate assessment"),
        ("assessment_type", "CaseAssessment instances"),
        ("assessments_many", "assessments must be a sequence of at most"),
        ("calibration_flag", "include_calibration must be a boolean"),
        ("k", "k must be a positive integer"),
    ],
)
def test_evaluate_corpus_rejects_invalid_runs_and_assessments(
    corpus: EvaluationCorpus, mutation: str, message: str
) -> None:
    results = list(_perfect_results(corpus))
    assessments: list[Any] = list(_perfect_assessments(corpus, labeled=False))
    if mutation == "missing":
        results.pop()
    elif mutation == "unexpected":
        results[0] = replace(results[0], case_id="case_unexpected")  # type: ignore[arg-type]
    elif mutation == "duplicate":
        results[1] = replace(results[1], case_id=results[0].case_id)
    elif mutation == "retrieved_bad":
        results[0] = replace(results[0], retrieved_evidence_ids=("bad",))
    elif mutation == "retrieved_sequence":
        results[0] = replace(results[0], retrieved_evidence_ids=cast(Any, []))
    elif mutation == "retrieved_duplicate":
        evidence_id = results[0].retrieved_evidence_ids[0]
        results[0] = replace(results[0], retrieved_evidence_ids=(evidence_id, evidence_id))
    elif mutation == "retrieved_many":
        results[0] = replace(
            results[0],
            retrieved_evidence_ids=tuple(
                f"evt_bound_{index}#obs_bound_{index}" for index in range(101)
            ),
        )
    elif mutation == "retrieved_limit":
        results[0] = replace(
            results[0],
            retrieved_evidence_ids=tuple(
                f"evt_extra_{index}#obs_extra_{index}" for index in range(11)
            ),
        )
    elif mutation == "cited_many":
        results[0] = replace(
            results[0],
            cited_evidence_ids=tuple(
                f"evt_bound_{index}#obs_bound_{index}" for index in range(101)
            ),
        )
    elif mutation == "status":
        results[0] = replace(results[0], answer_status="bad")
    elif mutation == "answered_citations_missing":
        answered = next(
            index for index, result in enumerate(results) if result.answer_status == "answered"
        )
        results[answered] = replace(results[answered], cited_evidence_ids=())
    elif mutation == "no_evidence_citations":
        no_evidence = next(
            index for index, result in enumerate(results) if result.answer_status == "no_evidence"
        )
        results[no_evidence] = replace(
            results[no_evidence],
            cited_evidence_ids=(corpus.cases[no_evidence].snapshot_evidence_ids[0],),
        )
    elif mutation == "answer":
        results[0] = replace(results[0], answer_text="")
    elif mutation == "abstention_missing":
        results[0] = replace(results[0], abstention_reason=None)
    elif mutation == "abstention_extra":
        results[1] = replace(results[1], abstention_reason="not applicable")
    elif mutation in {"claim_type", "claim_id", "claim_text", "claim_supported", "claim_missing"}:
        answered = next(
            index for index, result in enumerate(results) if result.answer_status == "answered"
        )
        claim = assessments[answered].claim
        assert claim is not None
        if mutation == "claim_type":
            assessments[answered] = replace(assessments[answered], claim=object())
        elif mutation == "claim_id":
            assessments[answered] = replace(
                assessments[answered], claim=replace(claim, claim_id="claim_wrong")
            )
        elif mutation == "claim_text":
            assessments[answered] = replace(
                assessments[answered], claim=replace(claim, claim_text="Different text")
            )
        elif mutation == "claim_supported":
            assessments[answered] = replace(
                assessments[answered], claim=replace(claim, supported=1)
            )
        else:
            assessments[answered] = replace(assessments[answered], claim=None)
    elif mutation == "claim_extra":
        assessments[0] = replace(
            assessments[0],
            claim=ClaimAssessment(
                claim_id=_claim_id(assessments[0].case_id),
                claim_text=results[0].answer_text,
                supported=True,
            ),
        )
    elif mutation == "confidence":
        results[0] = replace(results[0], confidence=float("nan"))
    elif mutation == "confidence_overflow":
        results[0] = replace(results[0], confidence=10**400)
    elif mutation == "confidence_negative_zero":
        results[0] = replace(results[0], confidence=-0.0)
    elif mutation == "no_evidence_confidence":
        negative = next(
            index for index, result in enumerate(results) if result.answer_status == "no_evidence"
        )
        results[negative] = replace(results[negative], confidence=0.5)
    elif mutation == "correct":
        assessments[0] = replace(assessments[0], correct=1)
    elif mutation == "correct_nonanswered":
        assessments[0] = replace(assessments[0], correct=True)
    elif mutation == "temporal_missing":
        assessments[-1] = replace(assessments[-1], temporal_correct=None)
    elif mutation == "temporal_extra":
        assessments[0] = replace(assessments[0], temporal_correct=True)
    elif mutation == "contradiction_missing":
        contradiction = next(
            index
            for index, assessment in enumerate(assessments)
            if assessment.case_id == "case_004"
        )
        assessments[contradiction] = replace(assessments[contradiction], contradiction_correct=None)
    elif mutation == "assessment_missing":
        assessments.pop()
    elif mutation == "assessment_duplicate":
        assessments[1] = replace(assessments[1], case_id=assessments[0].case_id)
    elif mutation == "assessment_type":
        assessments[0] = object()
    elif mutation == "assessments_many":
        assessments = [assessments[0]] * 1001

    run = _measured_run(corpus, results)
    if mutation == "wrong_type":
        run = replace(run, measured_results=(object(), *run.measured_results[1:]))  # type: ignore[arg-type]
    elif mutation == "run_many":
        run = replace(run, measured_results=(run.measured_results[0],) * 1001)
    elif mutation == "run_sequence":
        run = replace(run, measured_results=cast(Any, list(run.measured_results)))
    elif mutation == "latency":
        run = replace(
            run,
            measured_results=(
                replace(run.measured_results[0], latency_ms=-1.0),
                *run.measured_results[1:],
            ),
        )
    elif mutation == "latency_overflow":
        run = replace(
            run,
            measured_results=(
                replace(run.measured_results[0], latency_ms=10**400),
                *run.measured_results[1:],
            ),
        )
    elif mutation == "latency_negative_zero":
        run = replace(
            run,
            measured_results=(
                replace(run.measured_results[0], latency_ms=-0.0),
                *run.measured_results[1:],
            ),
        )

    with pytest.raises(EvaluationInputError, match=message):
        evaluate_corpus(
            corpus,
            run,
            assessments,
            k=cast(Any, 0 if mutation == "k" else 10),
            include_calibration=cast(Any, 1 if mutation == "calibration_flag" else False),
        )


def _provenance(
    *,
    reverse: bool = False,
    report_schema_version: str = REPORT_SCHEMA_VERSION,
) -> ReportProvenance:
    schema_versions = {
        "answer": "praxisledger.answer/v1",
        "evaluation_corpus": CORPUS_SCHEMA_VERSION,
        "evaluation_report": report_schema_version,
        "evaluation_snapshot": SNAPSHOT_SCHEMA_VERSION,
        "query": "praxisledger.query/v1",
    }
    adapter_versions = {"static-fixture": "v1"}
    environment = {"python": "3.14.6", "platform": "linux-x86_64"}
    if reverse:
        schema_versions = dict(reversed(tuple(schema_versions.items())))
        adapter_versions = dict(reversed(tuple(adapter_versions.items())))
        environment = dict(reversed(tuple(environment.items())))
    return ReportProvenance.create(
        source_revision="f6623191b57b6922ed0c1af8a65773ec983499a0",
        schema_versions=schema_versions,
        policy_version="evaluation-policy/v1",
        adapter_versions=adapter_versions,
        environment=environment,
        commands=(("uv", "run", "pytest", "tests/unit/test_evaluation.py", "-q"),),
        seed=17,
    )


def test_report_is_complete_reproducible_and_self_fingerprinting(
    corpus: EvaluationCorpus,
) -> None:
    run = _measured_run(corpus)
    assessments = _perfect_assessments(corpus, labeled=True)
    first = build_evaluation_report(
        corpus,
        run,
        assessments,
        _provenance(),
        k=5,
        include_calibration=True,
    )
    second = build_evaluation_report(
        corpus,
        replace(run, measured_results=tuple(reversed(run.measured_results))),
        tuple(reversed(assessments)),
        _provenance(reverse=True),
        k=5,
        include_calibration=True,
    )

    assert first.to_json() == second.to_json()
    assert first.report_fingerprint == second.report_fingerprint
    assert first.fingerprint_is_valid() is True
    document = first.as_dict()
    assert document["schema_version"] == REPORT_SCHEMA_VERSION
    assert document["adapter"] == {"name": "static-fixture", "version": "v1"}
    assert document["corpus_digest"] == CORPUS_DIGEST
    case_outcomes = cast(list[dict[str, Any]], document["case_outcomes"])
    assert [outcome["case_id"] for outcome in case_outcomes] == [
        case.case_id for case in corpus.cases
    ]
    assert all(outcome["realized_failure_labels"] == [] for outcome in case_outcomes)
    metrics = cast(dict[str, Any], document["metrics"])
    assert metrics["cutoff_k"] == 5
    assert metrics["calibration_case_count"] == 4
    assert document["ledger_snapshot_digests"] == {
        case.case_id: case.snapshot_digest for case in corpus.cases
    }
    provenance = cast(dict[str, Any], document["provenance"])
    assert provenance["source_revision"]
    assert provenance["schema_versions"]
    assert provenance["policy_version"]
    assert provenance["adapter_versions"]
    assert provenance["environment"]
    assert provenance["commands"]
    Draft202012Validator(load_schema("evaluation_report")).validate(document)
    assert parse_evaluation_report(document, corpus) == first

    tampered = replace(first, corpus_digest="sha256:" + ("0" * 64))
    assert tampered.fingerprint_is_valid() is False


def test_report_v2_round_trip_requires_structural_correctness_for_every_case(
    corpus: EvaluationCorpus,
) -> None:
    assessments = tuple(
        replace(assessment, correct=True)
        for assessment in _perfect_assessments(corpus, labeled=True)
    )
    report = build_evaluation_report(
        corpus,
        _measured_run(corpus),
        assessments,
        _provenance(report_schema_version=REPORT_SCHEMA_VERSION_V2),
        report_schema_version=REPORT_SCHEMA_VERSION_V2,
    )

    document = report.as_dict()
    assert document["schema_version"] == REPORT_SCHEMA_VERSION_V2
    assert parse_evaluation_report(document, corpus) == report
    assert report.metrics.abstention_correctness_rate == 1.0

    invalid = list(assessments)
    invalid[0] = replace(invalid[0], correct=None)
    with pytest.raises(EvaluationInputError, match="boolean for report v2"):
        build_evaluation_report(
            corpus,
            _measured_run(corpus),
            invalid,
            _provenance(report_schema_version=REPORT_SCHEMA_VERSION_V2),
            report_schema_version=REPORT_SCHEMA_VERSION_V2,
        )


def test_report_schema_binds_calibration_to_complete_correctness_labels(
    corpus: EvaluationCorpus,
) -> None:
    validator = Draft202012Validator(load_schema("evaluation_report"))
    calibrated = cast(
        dict[str, Any],
        build_evaluation_report(
            corpus,
            _measured_run(corpus),
            _perfect_assessments(corpus, labeled=True),
            _provenance(),
            include_calibration=True,
        ).as_dict(),
    )
    validator.validate(calibrated)

    answered = next(
        index
        for index, outcome in enumerate(calibrated["case_outcomes"])
        if outcome["answer_status"] == "answered"
    )
    missing_label = copy.deepcopy(calibrated)
    missing_label["case_outcomes"][answered]["assessment"]["correct"] = None
    assert list(validator.iter_errors(missing_label))

    missing_reliability = copy.deepcopy(calibrated)
    missing_reliability["metrics"]["reliability_bins"] = None
    assert list(validator.iter_errors(missing_reliability))

    uncalibrated = cast(
        dict[str, Any],
        build_evaluation_report(
            corpus,
            _measured_run(corpus),
            _perfect_assessments(corpus, labeled=False),
            _provenance(),
        ).as_dict(),
    )
    validator.validate(uncalibrated)

    unsupported_gap = copy.deepcopy(uncalibrated)
    unsupported_gap["metrics"]["confidence_accuracy_gap"] = 0.1
    assert list(validator.iter_errors(unsupported_gap))


@pytest.mark.parametrize(
    "mutation",
    [
        "answered_reason",
        "answered_claim",
        "nonanswered_claim",
        "nonanswered_correct",
        "temporal_applicability",
        "contradiction_applicability",
        "no_evidence_confidence",
        "answered_citations_missing",
        "no_evidence_citations",
        "case_kind",
    ],
)
def test_report_schema_rejects_python_impossible_case_outcomes(
    corpus: EvaluationCorpus, mutation: str
) -> None:
    document = cast(
        dict[str, Any],
        build_evaluation_report(
            corpus,
            _measured_run(corpus),
            _perfect_assessments(corpus, labeled=False),
            _provenance(),
        ).as_dict(),
    )
    outcomes = document["case_outcomes"]
    answered = next(item for item in outcomes if item["answer_status"] == "answered")
    nonanswered = next(item for item in outcomes if item["answer_status"] != "answered")
    no_evidence = next(item for item in outcomes if item["answer_status"] == "no_evidence")
    fact = next(item for item in outcomes if item["query_class"] == "fact_recovery")
    temporal = next(item for item in outcomes if item["query_class"] == "temporal_state")
    if mutation == "answered_reason":
        answered["abstention_reason"] = "not allowed"
    elif mutation == "answered_claim":
        answered["assessment"]["claim"] = None
    elif mutation == "nonanswered_claim":
        nonanswered["assessment"]["claim"] = answered["assessment"]["claim"]
    elif mutation == "nonanswered_correct":
        nonanswered["assessment"]["correct"] = True
    elif mutation == "temporal_applicability":
        fact["assessment"]["temporal_correct"] = True
    elif mutation == "contradiction_applicability":
        temporal["assessment"]["contradiction_correct"] = True
    elif mutation == "no_evidence_confidence":
        no_evidence["confidence"] = 0.8
    elif mutation == "answered_citations_missing":
        answered["cited_evidence_ids"] = []
    elif mutation == "no_evidence_citations":
        no_evidence["cited_evidence_ids"] = [
            no_evidence["retrieved_evidence_ids"][0]
            if no_evidence["retrieved_evidence_ids"]
            else "evt_fact_storage#obs_fact_storage"
        ]
    elif mutation == "case_kind":
        fact["case_kind"] = "temporal"

    assert list(Draft202012Validator(load_schema("evaluation_report")).iter_errors(document))


def test_report_retains_realized_failures_and_binds_provenance(
    corpus: EvaluationCorpus,
) -> None:
    results = list(_perfect_results(corpus))
    assessments = list(_perfect_assessments(corpus, labeled=False))
    index = next(index for index, result in enumerate(results) if result.case_id == "case_002")
    results[index] = replace(results[index], retrieved_evidence_ids=())
    claim = assessments[index].claim
    assert claim is not None
    assessments[index] = replace(assessments[index], claim=replace(claim, supported=False))
    run = _measured_run(corpus, results)

    report = build_evaluation_report(corpus, run, assessments, _provenance(), k=1)
    outcome = report.case_outcomes[index]
    assert outcome.realized_failure_labels == (
        "citation_error",
        "missed_evidence",
        "unsupported_claim",
    )
    assert report.metrics.cutoff_k == 1

    wrong_schemas = replace(_provenance(), schema_versions=(("query", "praxisledger.query/v1"),))
    with pytest.raises(EvaluationInputError, match="required report contracts exactly"):
        build_evaluation_report(corpus, run, assessments, wrong_schemas)

    wrong_adapter = replace(_provenance(), adapter_versions=(("static-fixture", "v2"),))
    with pytest.raises(EvaluationInputError, match="evaluated adapter"):
        build_evaluation_report(corpus, run, assessments, wrong_adapter)

    with pytest.raises(EvaluationInputError, match="provenance must be"):
        build_evaluation_report(corpus, run, assessments, cast(Any, object()))


def test_checked_in_report_fixture_has_a_valid_fingerprint(corpus: EvaluationCorpus) -> None:
    path = REPO_ROOT / "fixtures/contracts/valid/evaluation_report.json"
    document = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    fingerprint = document.pop("report_fingerprint")

    assert fingerprint_document(document) == fingerprint
    Draft202012Validator(load_schema("evaluation_report")).validate(
        {**document, "report_fingerprint": fingerprint}
    )
    parsed = parse_evaluation_report({**document, "report_fingerprint": fingerprint}, corpus)
    assert parsed.report_fingerprint == fingerprint


@pytest.mark.parametrize(
    "mutation",
    [
        "case_count",
        "latency_count",
        "snapshot_keys",
        "aggregate",
        "claim_binding",
        "fingerprint",
        "adapter",
    ],
)
def test_report_parser_recomputes_cross_field_integrity(
    corpus: EvaluationCorpus, mutation: str
) -> None:
    document = cast(
        dict[str, Any],
        build_evaluation_report(
            corpus,
            _measured_run(corpus),
            _perfect_assessments(corpus, labeled=False),
            _provenance(),
        ).as_dict(),
    )
    if mutation == "case_count":
        document["metrics"]["case_count"] += 1
    elif mutation == "latency_count":
        document["metrics"]["latency"]["count"] += 1
    elif mutation == "snapshot_keys":
        document["ledger_snapshot_digests"].pop(next(iter(document["ledger_snapshot_digests"])))
    elif mutation == "aggregate":
        document["metrics"]["citation_integrity_rate"] = 0.5
    elif mutation == "claim_binding":
        answered = next(
            item for item in document["case_outcomes"] if item["answer_status"] == "answered"
        )
        answered["assessment"]["claim"]["claim_text"] = "Unbound text"
    elif mutation == "fingerprint":
        document["report_fingerprint"] = "sha256:" + ("0" * 64)
    elif mutation == "adapter":
        document["adapter"]["version"] = "v2"

    with pytest.raises(EvaluationInputError):
        parse_evaluation_report(document, corpus)


@pytest.mark.parametrize("recompute_fingerprint", [False, True])
def test_report_parser_rejects_integer_for_float_substitution(
    corpus: EvaluationCorpus, *, recompute_fingerprint: bool
) -> None:
    document = cast(
        dict[str, Any],
        build_evaluation_report(
            corpus,
            _measured_run(corpus),
            _perfect_assessments(corpus, labeled=False),
            _provenance(),
        ).as_dict(),
    )
    assert document["case_outcomes"][0]["latency_ms"] == 1.0
    document["case_outcomes"][0]["latency_ms"] = 1
    if recompute_fingerprint:
        body = {key: value for key, value in document.items() if key != "report_fingerprint"}
        document["report_fingerprint"] = fingerprint_document(body)

    with pytest.raises(EvaluationInputError):
        parse_evaluation_report(document, corpus)


def test_report_builder_normalizes_integer_confidence_for_parser_round_trip(
    corpus: EvaluationCorpus,
) -> None:
    results = list(_perfect_results(corpus))
    answered = next(
        index for index, result in enumerate(results) if result.answer_status == "answered"
    )
    results[answered] = replace(results[answered], confidence=1)
    report = build_evaluation_report(
        corpus,
        _measured_run(corpus, results),
        _perfect_assessments(corpus, labeled=False, results=results),
        _provenance(),
    )

    assert report.case_outcomes[answered].confidence == 1.0
    assert isinstance(report.case_outcomes[answered].confidence, float)
    assert parse_evaluation_report(report.as_dict(), corpus) == report


def test_report_parser_rejects_refingerprinted_negative_zero(
    corpus: EvaluationCorpus,
) -> None:
    document = cast(
        dict[str, Any],
        build_evaluation_report(
            corpus,
            _measured_run(corpus),
            _perfect_assessments(corpus, labeled=False),
            _provenance(),
        ).as_dict(),
    )
    document["case_outcomes"][0]["latency_ms"] = -0.0
    body = {key: value for key, value in document.items() if key != "report_fingerprint"}
    document["report_fingerprint"] = fingerprint_document(body)

    with pytest.raises(EvaluationInputError, match="negative zero"):
        parse_evaluation_report(document, corpus)


def test_canonical_json_rejects_non_finite_numbers() -> None:
    with pytest.raises(ValueError, match="JSON compliant"):
        canonical_json({"value": float("nan")})


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("failure_labels", "realized_failure_labels must contain at most 6"),
        ("snapshot_map", "ledger_snapshot_digests must contain at most 1000"),
        ("reliability_bins", "reliability_bins must contain at most 1000"),
        ("command_arguments", "commands\\[0\\] must contain at most 100"),
    ],
)
def test_report_parser_preflights_collection_bounds_before_fingerprinting(
    corpus: EvaluationCorpus, mutation: str, message: str
) -> None:
    document = cast(
        dict[str, Any],
        build_evaluation_report(
            corpus,
            _measured_run(corpus),
            _perfect_assessments(corpus, labeled=True),
            _provenance(),
            include_calibration=True,
        ).as_dict(),
    )
    if mutation == "failure_labels":
        document["case_outcomes"][0]["realized_failure_labels"] = ["citation_error"] * 7
    elif mutation == "snapshot_map":
        document["ledger_snapshot_digests"] = {
            f"case_bound_{index:04d}": "sha256:" + ("0" * 64) for index in range(1001)
        }
    elif mutation == "reliability_bins":
        first_bin = document["metrics"]["reliability_bins"][0]
        document["metrics"]["reliability_bins"] = [first_bin] * 1001
    elif mutation == "command_arguments":
        document["provenance"]["commands"][0] = ["argument"] * 101

    with pytest.raises(EvaluationInputError, match=message):
        parse_evaluation_report(document, corpus)


@pytest.mark.parametrize(
    "mutation",
    [
        "corpus_type",
        "root_type",
        "root_keys",
        "schema",
        "corpus_identity",
        "adapter_type",
        "adapter_keys",
        "adapter_name_type",
        "outcomes_type",
        "outcomes_empty",
        "outcomes_missing",
        "outcomes_many",
        "case_identity",
        "retrieved_type",
        "retrieved_many",
        "cited_many",
        "status_type",
        "reason_type",
        "confidence_type",
        "confidence_overflow",
        "assessment_type",
        "claim_type",
        "claim_supported_type",
        "claim_id_type",
        "correct_type",
        "commands_type",
        "commands_many",
        "command_arguments_many",
        "seed_type",
        "mapping_type",
        "mapping_many",
        "cutoff_type",
    ],
)
def test_report_parser_rejects_malformed_cross_process_shapes(
    corpus: EvaluationCorpus, mutation: str
) -> None:
    document: Any = build_evaluation_report(
        corpus,
        _measured_run(corpus),
        _perfect_assessments(corpus, labeled=False),
        _provenance(),
    ).as_dict()
    supplied_corpus: Any = corpus
    if mutation == "corpus_type":
        supplied_corpus = object()
    elif mutation == "root_type":
        document = []
    elif mutation == "root_keys":
        document.pop("adapter")
    elif mutation == "schema":
        document["schema_version"] = "future"
    elif mutation == "corpus_identity":
        document["corpus_id"] = "different"
    elif mutation == "adapter_type":
        document["adapter"] = []
    elif mutation == "adapter_keys":
        document["adapter"]["unexpected"] = True
    elif mutation == "adapter_name_type":
        document["adapter"]["name"] = 1
    elif mutation == "outcomes_type":
        document["case_outcomes"] = {}
    elif mutation == "outcomes_empty":
        document["case_outcomes"] = []
    elif mutation == "outcomes_missing":
        document["case_outcomes"].pop()
    elif mutation == "outcomes_many":
        document["case_outcomes"] = [document["case_outcomes"][0]] * 1001
    elif mutation == "case_identity":
        document["case_outcomes"][0]["case_kind"] = "positive"
    elif mutation == "retrieved_type":
        document["case_outcomes"][0]["retrieved_evidence_ids"] = {}
    elif mutation == "retrieved_many":
        document["case_outcomes"][0]["retrieved_evidence_ids"] = ["value"] * 10001
    elif mutation == "cited_many":
        document["case_outcomes"][0]["cited_evidence_ids"] = [
            f"evt_bound_{index}#obs_bound_{index}" for index in range(101)
        ]
    elif mutation == "status_type":
        document["case_outcomes"][0]["answer_status"] = 1
    elif mutation == "reason_type":
        document["case_outcomes"][0]["abstention_reason"] = 1
    elif mutation == "confidence_type":
        document["case_outcomes"][0]["confidence"] = True
    elif mutation == "confidence_overflow":
        document["case_outcomes"][0]["confidence"] = 10**400
    elif mutation == "assessment_type":
        document["case_outcomes"][0]["assessment"] = []
    elif mutation == "claim_type":
        answered = next(
            item for item in document["case_outcomes"] if item["answer_status"] == "answered"
        )
        answered["assessment"]["claim"] = []
    elif mutation == "claim_supported_type":
        answered = next(
            item for item in document["case_outcomes"] if item["answer_status"] == "answered"
        )
        answered["assessment"]["claim"]["supported"] = 1
    elif mutation == "claim_id_type":
        answered = next(
            item for item in document["case_outcomes"] if item["answer_status"] == "answered"
        )
        answered["assessment"]["claim"]["claim_id"] = 1
    elif mutation == "correct_type":
        document["case_outcomes"][0]["assessment"]["correct"] = 1
    elif mutation == "commands_type":
        document["provenance"]["commands"] = {}
    elif mutation == "commands_many":
        document["provenance"]["commands"] = [["pytest"]] * 101
    elif mutation == "command_arguments_many":
        document["provenance"]["commands"] = [["argument"] * 101]
    elif mutation == "seed_type":
        document["provenance"]["seed"] = True
    elif mutation == "mapping_type":
        document["provenance"]["environment"] = []
    elif mutation == "mapping_many":
        document["provenance"]["environment"] = {f"key-{index}": "value" for index in range(101)}
    elif mutation == "cutoff_type":
        document["metrics"]["cutoff_k"] = True

    with pytest.raises(EvaluationInputError):
        parse_evaluation_report(document, cast(Any, supplied_corpus))


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("source", "source_revision"),
        ("policy", "policy_version"),
        ("policy_long", "policy_version"),
        ("seed", "seed"),
        ("schemas_empty", "schema_versions must be a non-empty"),
        ("schemas_value", "schema_versions keys and values"),
        ("schemas_key_long", "schema_versions keys and values"),
        ("schemas_value_long", "schema_versions keys and values"),
        ("schemas_many", "schema_versions must contain at most"),
        ("adapters_empty", "adapter_versions must be a non-empty"),
        ("environment_empty", "environment must be a non-empty"),
        ("commands_empty", "commands must be a non-empty"),
        ("command_string", "argv sequence"),
        ("commands_many", "commands must contain at most"),
        ("command_arguments_many", "commands must contain 1 to 100 arguments"),
        ("command_argument", "commands must contain 1 to 100 arguments"),
        ("command_argument_long", "commands must contain 1 to 100 arguments"),
    ],
)
def test_report_provenance_rejects_missing_reproducibility_inputs(
    mutation: str, message: str
) -> None:
    arguments: dict[str, Any] = {
        "source_revision": "a" * 40,
        "schema_versions": {"query": "v1"},
        "policy_version": "policy/v1",
        "adapter_versions": {"fixture": "v1"},
        "environment": {"python": "3.14"},
        "commands": (("pytest", "-q"),),
        "seed": None,
    }
    if mutation == "source":
        arguments["source_revision"] = ""
    elif mutation == "policy":
        arguments["policy_version"] = ""
    elif mutation == "policy_long":
        arguments["policy_version"] = "p" * 201
    elif mutation == "seed":
        arguments["seed"] = True
    elif mutation == "schemas_empty":
        arguments["schema_versions"] = {}
    elif mutation == "schemas_value":
        arguments["schema_versions"] = {"query": ""}
    elif mutation == "schemas_key_long":
        arguments["schema_versions"] = {"q" * 201: "v1"}
    elif mutation == "schemas_value_long":
        arguments["schema_versions"] = {"query": "v" * 201}
    elif mutation == "schemas_many":
        arguments["schema_versions"] = {f"schema_{index}": "v1" for index in range(101)}
    elif mutation == "adapters_empty":
        arguments["adapter_versions"] = {}
    elif mutation == "environment_empty":
        arguments["environment"] = {}
    elif mutation == "commands_empty":
        arguments["commands"] = ()
    elif mutation == "commands_many":
        arguments["commands"] = (("pytest",),) * 101
    elif mutation == "command_arguments_many":
        arguments["commands"] = (tuple(f"arg-{index}" for index in range(101)),)
    elif mutation == "command_string":
        arguments["commands"] = ("pytest",)
    elif mutation == "command_argument":
        arguments["commands"] = (("pytest", ""),)
    elif mutation == "command_argument_long":
        arguments["commands"] = (("x" * 10001,),)

    with pytest.raises(EvaluationInputError, match=message):
        ReportProvenance.create(**arguments)


def test_report_provenance_constructor_cannot_bypass_invariants() -> None:
    with pytest.raises(EvaluationInputError, match="schema_versions must be a non-empty"):
        replace(_provenance(), schema_versions=())
    with pytest.raises(EvaluationInputError, match="sorted unique keys"):
        replace(_provenance(), environment=(("z", "1"), ("a", "2")))
    with pytest.raises(EvaluationInputError, match="commands must contain"):
        replace(_provenance(), commands=cast(Any, ("pytest",)))
    with pytest.raises(EvaluationInputError, match="source_revision"):
        replace(_provenance(), source_revision="invalid")
    with pytest.raises(EvaluationInputError, match="seed"):
        replace(_provenance(), seed=True)
    with pytest.raises(EvaluationInputError, match="schema_versions must contain at most"):
        replace(
            _provenance(),
            schema_versions=tuple((f"schema-{index}", "v1") for index in range(101)),
        )
    with pytest.raises(EvaluationInputError, match="keys and values"):
        replace(_provenance(), adapter_versions=cast(Any, (("adapter", 1),)))
    with pytest.raises(EvaluationInputError, match="commands must be a non-empty"):
        replace(_provenance(), commands=cast(Any, []))
    with pytest.raises(EvaluationInputError, match="commands must contain at most"):
        replace(_provenance(), commands=(("pytest",),) * 101)
