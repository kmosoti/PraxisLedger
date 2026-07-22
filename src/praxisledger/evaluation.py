"""Frozen-corpus validation, deterministic metrics, and evaluation reports."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Protocol, Self, cast

CORPUS_SCHEMA_VERSION: Final = "praxisledger.evaluation-corpus/v1"
SNAPSHOT_SCHEMA_VERSION: Final = "praxisledger.evaluation-snapshot/v1"
REPORT_SCHEMA_VERSION: Final = "praxisledger.evaluation_report/v1"
REPORT_SCHEMA_VERSION_V2: Final = "praxisledger.evaluation_report/v2"

QUERY_CLASSES: Final[tuple[str, ...]] = (
    "capability_synthesis",
    "contradiction_supersession",
    "fact_recovery",
    "temporal_state",
)
CASE_KINDS: Final[tuple[str, ...]] = (
    "abstention",
    "contradiction",
    "negative",
    "positive",
    "temporal",
)
ANSWER_STATUSES: Final[tuple[str, ...]] = ("abstained", "answered", "no_evidence")
FAILURE_LABELS: Final[tuple[str, ...]] = (
    "citation_error",
    "contradiction_error",
    "incorrect_abstention",
    "missed_evidence",
    "temporal_error",
    "unsupported_claim",
)

_QUERY_ID_PATTERN: Final = re.compile(r"qry_[a-z0-9][a-z0-9._-]{0,127}")
_CASE_ID_PATTERN: Final = re.compile(r"case_[a-z0-9][a-z0-9._-]{0,127}")
_EVENT_ID_PATTERN: Final = re.compile(r"evt_[a-z0-9][a-z0-9._-]{0,127}")
_OBSERVATION_ID_PATTERN: Final = re.compile(r"obs_[a-z0-9][a-z0-9._-]{0,127}")
_ENTITY_ID_PATTERN: Final = re.compile(r"ent_[a-z0-9][a-z0-9._-]{0,127}")
_DIGEST_PATTERN: Final = re.compile(r"sha256:[0-9a-f]{64}")
_CORPUS_ID_PATTERN: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
_RETRIEVAL_MODES: Final = frozenset(("exact", "graph", "lexical", "temporal"))
_SNAPSHOT_STATUSES: Final = frozenset(("active", "retracted", "superseded"))
_REQUIRED_COVERAGE: Final[Mapping[str, frozenset[str]]] = {
    "capability_synthesis": frozenset(("abstention", "positive")),
    "contradiction_supersession": frozenset(("abstention", "contradiction")),
    "fact_recovery": frozenset(("negative", "positive")),
    "temporal_state": frozenset(("abstention", "temporal")),
}
_REQUIRED_REPORT_SCHEMA_VERSIONS_V1: Final[Mapping[str, str]] = {
    "answer": "praxisledger.answer/v1",
    "evaluation_corpus": CORPUS_SCHEMA_VERSION,
    "evaluation_report": REPORT_SCHEMA_VERSION,
    "evaluation_snapshot": SNAPSHOT_SCHEMA_VERSION,
    "query": "praxisledger.query/v1",
}
_REQUIRED_REPORT_SCHEMA_VERSIONS_V2: Final[Mapping[str, str]] = {
    **_REQUIRED_REPORT_SCHEMA_VERSIONS_V1,
    "evaluation_report": REPORT_SCHEMA_VERSION_V2,
}
_SOURCE_REVISION_PATTERN: Final = re.compile(r"[0-9a-f]{40}")
_CLAIM_ID_PATTERN: Final = re.compile(r"claim_[a-z0-9][a-z0-9._-]{0,127}")
_MAX_CORPUS_FILE_BYTES: Final = 4 * 1024 * 1024
_MAX_CORPUS_CASES: Final = 1_000
_MAX_SNAPSHOT_EVIDENCE: Final = 10_000
_MAX_PROVENANCE_ENTRIES: Final = 100
_MAX_COMMANDS: Final = 100
_MAX_COMMAND_ARGUMENTS: Final = 100
_MAX_COMMAND_ARGUMENT_LENGTH: Final = 10_000
_MAX_RESULT_EVIDENCE_IDS: Final = 100


class CorpusValidationError(ValueError):
    """Raised when a gold-corpus document violates its frozen contract."""


class EvaluationInputError(ValueError):
    """Raised when bounded adapter results cannot be evaluated safely."""


class CalibrationUnavailableError(EvaluationInputError):
    """Raised when calibration is requested without complete correctness labels."""


@dataclass(frozen=True, slots=True)
class EvaluationCase:
    """Validated private case metadata including gold expectations and scoring policy."""

    case_id: str
    case_kind: str
    query_id: str
    query_class: str
    query_document_json: str
    snapshot_document_json: str
    snapshot_digest: str
    snapshot_evidence_ids: tuple[str, ...]
    expected_evidence_ids: tuple[str, ...]
    allowed_statuses: tuple[str, ...]
    expected_answer_text: str | None
    allowed_abstention_reasons: tuple[str, ...]
    failure_labels: tuple[str, ...]
    required_citations: bool
    evaluate_temporal_correctness: bool
    evaluate_contradiction_correctness: bool

    def query_document(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.query_document_json))

    def snapshot_document(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.snapshot_document_json))


@dataclass(frozen=True, slots=True)
class EvaluationTask:
    """Gold-free query and snapshot view supplied to one treatment adapter."""

    case_id: str
    query_id: str
    query_class: str
    query_document_json: str
    snapshot_document_json: str
    snapshot_digest: str

    def query_document(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.query_document_json))

    def snapshot_document(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.snapshot_document_json))


@dataclass(frozen=True, slots=True)
class EvaluationCorpus:
    """Immutable, validated corpus with canonical serialization and identity."""

    corpus_id: str
    cases: tuple[EvaluationCase, ...]
    canonical_json: str
    digest: str

    def as_dict(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.canonical_json))


@dataclass(frozen=True, slots=True)
class CaseResult:
    """Bounded treatment output without assessment labels or timing claims."""

    case_id: str
    retrieved_evidence_ids: tuple[str, ...]
    answer_status: str
    answer_text: str
    abstention_reason: str | None
    cited_evidence_ids: tuple[str, ...]
    confidence: float


@dataclass(frozen=True, slots=True)
class ClaimAssessment:
    """One independent support judgment bound to the complete answered text."""

    claim_id: str
    claim_text: str
    supported: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "claim_id": self.claim_id,
            "claim_text": self.claim_text,
            "supported": self.supported,
        }


@dataclass(frozen=True, slots=True)
class CaseAssessment:
    """Independent labels applied after a treatment has produced its output."""

    case_id: str
    claim: ClaimAssessment | None
    temporal_correct: bool | None = None
    contradiction_correct: bool | None = None
    correct: bool | None = None


@dataclass(frozen=True, slots=True)
class MeasuredCaseResult:
    """One adapter result paired with harness-measured monotonic elapsed time."""

    result: CaseResult
    latency_ms: float


@dataclass(frozen=True, slots=True)
class EvaluationRun:
    """One bounded adapter treatment over a corpus."""

    adapter_name: str
    adapter_version: str
    measured_results: tuple[MeasuredCaseResult, ...]


class EvaluationAdapter(Protocol):
    """Bounded treatment adapter; corpus validation does not require an implementation."""

    @property
    def name(self) -> str:
        """Return the stable adapter name recorded in report provenance."""

    @property
    def version(self) -> str:
        """Return the exact adapter version recorded in report provenance."""

    def evaluate(self, task: EvaluationTask) -> CaseResult:
        """Evaluate one gold-free query and frozen-snapshot task."""


@dataclass(frozen=True, slots=True)
class RetrievalMetrics:
    precision_at_k: float
    recall_at_k: float | None


@dataclass(frozen=True, slots=True)
class LatencySummary:
    count: int
    p50_ms: float
    p95_ms: float


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    query_class: str
    lower_bound: float
    upper_bound: float
    count: int
    mean_confidence: float
    observed_accuracy: float

    def as_dict(self) -> dict[str, object]:
        return {
            "count": self.count,
            "lower_bound": self.lower_bound,
            "mean_confidence": self.mean_confidence,
            "observed_accuracy": self.observed_accuracy,
            "query_class": self.query_class,
            "upper_bound": self.upper_bound,
        }


@dataclass(frozen=True, slots=True)
class EvaluationMetrics:
    case_count: int
    cutoff_k: int
    evidence_precision_at_k: float
    evidence_recall_at_k: float | None
    exact_match_rate: float | None
    normalized_match_rate: float | None
    latency: LatencySummary
    unsupported_claim_rate: float | None
    temporal_correctness_rate: float | None
    contradiction_correctness_rate: float | None
    abstention_correctness_rate: float
    citation_integrity_rate: float
    calibration_case_count: int
    brier_score: float | None
    confidence_accuracy_gap: float | None
    reliability_bins: tuple[ReliabilityBin, ...] | None

    def as_dict(self) -> dict[str, object]:
        return {
            "abstention_correctness_rate": self.abstention_correctness_rate,
            "brier_score": self.brier_score,
            "calibration_case_count": self.calibration_case_count,
            "case_count": self.case_count,
            "citation_integrity_rate": self.citation_integrity_rate,
            "confidence_accuracy_gap": self.confidence_accuracy_gap,
            "contradiction_correctness_rate": self.contradiction_correctness_rate,
            "cutoff_k": self.cutoff_k,
            "evidence_precision_at_k": self.evidence_precision_at_k,
            "evidence_recall_at_k": self.evidence_recall_at_k,
            "exact_match_rate": self.exact_match_rate,
            "latency": {
                "count": self.latency.count,
                "p50_ms": self.latency.p50_ms,
                "p95_ms": self.latency.p95_ms,
            },
            "normalized_match_rate": self.normalized_match_rate,
            "reliability_bins": (
                None
                if self.reliability_bins is None
                else [item.as_dict() for item in self.reliability_bins]
            ),
            "temporal_correctness_rate": self.temporal_correctness_rate,
            "unsupported_claim_rate": self.unsupported_claim_rate,
        }


@dataclass(frozen=True, slots=True)
class EvaluationCaseOutcome:
    """Deterministic per-case evidence retained in a public evaluation report."""

    case_id: str
    case_kind: str
    query_class: str
    retrieved_evidence_ids: tuple[str, ...]
    answer_status: str
    answer_text: str
    abstention_reason: str | None
    cited_evidence_ids: tuple[str, ...]
    confidence: float
    latency_ms: float
    claim: ClaimAssessment | None
    temporal_correct: bool | None
    contradiction_correct: bool | None
    correct: bool | None
    realized_failure_labels: tuple[str, ...]

    def as_dict(self, report_schema_version: str = REPORT_SCHEMA_VERSION) -> dict[str, object]:
        if report_schema_version not in {REPORT_SCHEMA_VERSION, REPORT_SCHEMA_VERSION_V2}:
            raise EvaluationInputError("unsupported evaluation report schema version")
        return {
            "abstention_reason": self.abstention_reason,
            "answer_status": self.answer_status,
            "answer_text": self.answer_text,
            "assessment": {
                "claim": None if self.claim is None else self.claim.as_dict(),
                "contradiction_correct": self.contradiction_correct,
                "correct": self.correct,
                "temporal_correct": self.temporal_correct,
            },
            "case_id": self.case_id,
            "case_kind": self.case_kind,
            "cited_evidence_ids": list(self.cited_evidence_ids),
            "confidence": self.confidence,
            "latency_ms": self.latency_ms,
            "query_class": self.query_class,
            "realized_failure_labels": list(self.realized_failure_labels),
            "retrieved_evidence_ids": list(self.retrieved_evidence_ids),
        }


@dataclass(frozen=True, slots=True)
class ReportProvenance:
    """Required reproducibility inputs, frozen into deterministic tuple order."""

    source_revision: str
    schema_versions: tuple[tuple[str, str], ...]
    policy_version: str
    adapter_versions: tuple[tuple[str, str], ...]
    environment: tuple[tuple[str, str], ...]
    commands: tuple[tuple[str, ...], ...]
    seed: int | None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.source_revision, str)
            or _SOURCE_REVISION_PATTERN.fullmatch(self.source_revision) is None
        ):
            raise EvaluationInputError("source_revision must be a 40-character lowercase git SHA")
        _require_nonempty_evaluation_string(self.policy_version, "policy_version")
        if self.seed is not None and (
            isinstance(self.seed, bool) or not isinstance(self.seed, int)
        ):
            raise EvaluationInputError("seed must be an integer or null")
        for name, values in (
            ("schema_versions", self.schema_versions),
            ("adapter_versions", self.adapter_versions),
            ("environment", self.environment),
        ):
            if not values:
                raise EvaluationInputError(f"{name} must be a non-empty mapping")
            if len(values) > _MAX_PROVENANCE_ENTRIES:
                raise EvaluationInputError(
                    f"{name} must contain at most {_MAX_PROVENANCE_ENTRIES} entries"
                )
            if any(
                not isinstance(key, str)
                or not 1 <= len(key) <= 200
                or not isinstance(value, str)
                or not 1 <= len(value) <= 200
                for key, value in values
            ):
                raise EvaluationInputError(
                    f"{name} keys and values must contain 1 to 200 characters"
                )
            if values != tuple(sorted(values)) or len({key for key, _ in values}) != len(values):
                raise EvaluationInputError(f"{name} must have sorted unique keys")
        if not isinstance(self.commands, tuple) or not self.commands:
            raise EvaluationInputError("commands must be a non-empty sequence")
        if len(self.commands) > _MAX_COMMANDS:
            raise EvaluationInputError(f"commands must contain at most {_MAX_COMMANDS} entries")
        if any(
            not isinstance(command, tuple)
            or not command
            or len(command) > _MAX_COMMAND_ARGUMENTS
            or any(
                not isinstance(argument, str)
                or not 1 <= len(argument) <= _MAX_COMMAND_ARGUMENT_LENGTH
                for argument in command
            )
            for command in self.commands
        ):
            raise EvaluationInputError(
                "commands must contain 1 to 100 arguments of 1 to 10000 characters"
            )

    @classmethod
    def create(
        cls,
        *,
        source_revision: str,
        schema_versions: Mapping[str, str],
        policy_version: str,
        adapter_versions: Mapping[str, str],
        environment: Mapping[str, str],
        commands: Sequence[Sequence[str]],
        seed: int | None = None,
    ) -> Self:
        if (
            not isinstance(source_revision, str)
            or _SOURCE_REVISION_PATTERN.fullmatch(source_revision) is None
        ):
            raise EvaluationInputError("source_revision must be a 40-character lowercase git SHA")
        _require_nonempty_evaluation_string(policy_version, "policy_version")
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
            raise EvaluationInputError("seed must be an integer or null")
        frozen_commands = _freeze_commands(commands)
        return cls(
            source_revision=source_revision,
            schema_versions=_freeze_string_mapping(schema_versions, "schema_versions"),
            policy_version=policy_version,
            adapter_versions=_freeze_string_mapping(adapter_versions, "adapter_versions"),
            environment=_freeze_string_mapping(environment, "environment"),
            commands=frozen_commands,
            seed=seed,
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "adapter_versions": dict(self.adapter_versions),
            "commands": [list(command) for command in self.commands],
            "environment": dict(self.environment),
            "policy_version": self.policy_version,
            "schema_versions": dict(self.schema_versions),
            "seed": self.seed,
            "source_revision": self.source_revision,
        }


@dataclass(frozen=True, slots=True)
class EvaluationReport:
    """Deterministically serialized result and its self-verifiable fingerprint."""

    corpus_id: str
    corpus_digest: str
    adapter_name: str
    adapter_version: str
    snapshot_digests: tuple[tuple[str, str], ...]
    case_outcomes: tuple[EvaluationCaseOutcome, ...]
    provenance: ReportProvenance
    metrics: EvaluationMetrics
    report_fingerprint: str
    schema_version: str = REPORT_SCHEMA_VERSION

    def as_dict(self) -> dict[str, object]:
        document = self._body()
        document["report_fingerprint"] = self.report_fingerprint
        return document

    def to_json(self) -> str:
        return canonical_json(self.as_dict())

    def fingerprint_is_valid(self) -> bool:
        return fingerprint_document(self._body()) == self.report_fingerprint

    def _body(self) -> dict[str, object]:
        return {
            "adapter": {"name": self.adapter_name, "version": self.adapter_version},
            "corpus_digest": self.corpus_digest,
            "corpus_id": self.corpus_id,
            "case_outcomes": [
                outcome.as_dict(self.schema_version) for outcome in self.case_outcomes
            ],
            "ledger_snapshot_digests": dict(self.snapshot_digests),
            "metrics": self.metrics.as_dict(),
            "provenance": self.provenance.as_dict(),
            "schema_version": self.schema_version,
        }


def canonical_json(document: object) -> str:
    """Serialize JSON-compatible data with stable object ordering and no incidental whitespace."""

    return json.dumps(
        document,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def fingerprint_document(document: object) -> str:
    """Fingerprint a JSON-compatible document's canonical UTF-8 representation."""

    payload = canonical_json(document).encode("utf-8")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def load_evaluation_corpus(path: str | Path) -> EvaluationCorpus:
    """Load and validate a frozen evaluation corpus from one JSON file."""

    source = Path(path)
    try:
        with source.open("rb") as stream:
            payload = stream.read(_MAX_CORPUS_FILE_BYTES + 1)
        if len(payload) > _MAX_CORPUS_FILE_BYTES:
            raise CorpusValidationError(f"evaluation corpus exceeds {_MAX_CORPUS_FILE_BYTES} bytes")
        document: object = json.loads(payload.decode("utf-8"))
    except CorpusValidationError:
        raise
    except (OSError, RecursionError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CorpusValidationError(f"cannot load evaluation corpus {source}") from error
    return parse_evaluation_corpus(document)


def parse_evaluation_corpus(document: object) -> EvaluationCorpus:
    """Validate an already-decoded corpus independently of any retriever."""

    root = _require_object(document, "corpus")
    _require_keys(root, {"schema_version", "corpus_id", "cases"}, set(), "corpus")
    schema_version = _require_string(root["schema_version"], "corpus.schema_version")
    if schema_version != CORPUS_SCHEMA_VERSION:
        raise CorpusValidationError(f"corpus.schema_version must be {CORPUS_SCHEMA_VERSION!r}")
    corpus_id = _require_pattern(root["corpus_id"], _CORPUS_ID_PATTERN, "corpus.corpus_id")
    case_documents = _require_array(root["cases"], "corpus.cases")
    if not case_documents:
        raise CorpusValidationError("corpus.cases must not be empty")
    if len(case_documents) > _MAX_CORPUS_CASES:
        raise CorpusValidationError(f"corpus.cases must contain at most {_MAX_CORPUS_CASES} cases")

    cases = tuple(
        _parse_case(case_document, f"corpus.cases[{index}]")
        for index, case_document in enumerate(case_documents)
    )
    case_ids = tuple(case.case_id for case in cases)
    query_ids = tuple(case.query_id for case in cases)
    _require_sorted_unique(case_ids, "corpus case IDs")
    if len(set(query_ids)) != len(query_ids):
        raise CorpusValidationError("corpus query IDs must be unique")
    _validate_coverage(cases)

    serialized = canonical_json(root)
    return EvaluationCorpus(
        corpus_id=corpus_id,
        cases=cases,
        canonical_json=serialized,
        digest=fingerprint_document(root),
    )


def evidence_metrics_at_k(
    retrieved_evidence_ids: Sequence[str],
    expected_evidence_ids: Sequence[str],
    *,
    k: int,
) -> RetrievalMetrics:
    """Calculate bounded evidence precision and labeled recall at a cutoff."""

    if isinstance(k, bool) or not isinstance(k, int) or k <= 0:
        raise EvaluationInputError("k must be a positive integer")
    if isinstance(retrieved_evidence_ids, (str, bytes)) or isinstance(
        expected_evidence_ids, (str, bytes)
    ):
        raise EvaluationInputError("each evidence-ID input must be a sequence of evidence IDs")
    if len(retrieved_evidence_ids) > 100 or len(expected_evidence_ids) > 100:
        raise EvaluationInputError("evidence-ID inputs must contain at most 100 values")
    retrieved = tuple(retrieved_evidence_ids)
    expected = tuple(expected_evidence_ids)
    _validate_evidence_id_sequence(retrieved, "retrieved_evidence_ids")
    _validate_evidence_id_sequence(expected, "expected_evidence_ids")
    top_k = retrieved[:k]
    expected_set = set(expected)
    hits = len(set(top_k) & expected_set)
    precision = hits / len(top_k) if top_k else (1.0 if not expected else 0.0)
    recall = None if not expected else hits / len(expected)
    return RetrievalMetrics(precision_at_k=precision, recall_at_k=recall)


def exact_match(actual: str, expected: str) -> float:
    if not isinstance(actual, str) or not isinstance(expected, str):
        raise TypeError("exact-match inputs must be strings")
    return float(actual == expected)


def normalize_text(value: str) -> str:
    """Normalize case, Unicode compatibility forms, punctuation, and whitespace."""

    if not isinstance(value, str):
        raise TypeError("text to normalize must be a string")
    normalized = unicodedata.normalize("NFKC", value).casefold()
    without_punctuation = "".join(
        " " if unicodedata.category(character).startswith("P") else character
        for character in normalized
    )
    return " ".join(without_punctuation.split())


def normalized_match(actual: str, expected: str) -> float:
    return float(normalize_text(actual) == normalize_text(expected))


def latency_percentiles(latencies_ms: Sequence[float]) -> LatencySummary:
    """Return deterministic linearly interpolated p50 and p95 latency."""

    if isinstance(latencies_ms, (str, bytes)) or len(latencies_ms) > _MAX_CORPUS_CASES:
        raise EvaluationInputError(
            f"latencies_ms must be a sequence of at most {_MAX_CORPUS_CASES} values"
        )
    values = tuple(_require_finite_nonnegative(value, "latency") for value in latencies_ms)
    if not values:
        raise EvaluationInputError("latencies_ms must not be empty")
    ordered = tuple(sorted(values))
    return LatencySummary(
        count=len(ordered),
        p50_ms=_percentile(ordered, 0.50),
        p95_ms=_percentile(ordered, 0.95),
    )


def run_evaluation_adapter(
    corpus: EvaluationCorpus,
    adapter: EvaluationAdapter,
    *,
    clock_ns: Callable[[], int] = time.perf_counter_ns,
) -> EvaluationRun:
    """Run and time one adapter call per frozen case using a monotonic clock boundary."""

    if not isinstance(corpus, EvaluationCorpus):
        raise EvaluationInputError("corpus must be an EvaluationCorpus")
    adapter_name = _require_nonempty_evaluation_string(adapter.name, "adapter.name")
    adapter_version = _require_nonempty_evaluation_string(adapter.version, "adapter.version")
    if not callable(clock_ns):
        raise EvaluationInputError("clock_ns must be callable")

    measured: list[MeasuredCaseResult] = []
    for case in corpus.cases:
        task = EvaluationTask(
            case_id=case.case_id,
            query_id=case.query_id,
            query_class=case.query_class,
            query_document_json=case.query_document_json,
            snapshot_document_json=case.snapshot_document_json,
            snapshot_digest=case.snapshot_digest,
        )
        started = _require_clock_tick(clock_ns(), "clock start")
        result = adapter.evaluate(task)
        finished = _require_clock_tick(clock_ns(), "clock finish")
        if finished < started:
            raise EvaluationInputError("clock_ns must not move backwards")
        _validate_case_result(case, result)
        measured.append(
            MeasuredCaseResult(result=result, latency_ms=(finished - started) / 1_000_000)
        )
    return EvaluationRun(
        adapter_name=adapter_name,
        adapter_version=adapter_version,
        measured_results=tuple(measured),
    )


def evaluate_corpus(
    corpus: EvaluationCorpus,
    run: EvaluationRun,
    assessments: Sequence[CaseAssessment],
    *,
    k: int = 10,
    include_calibration: bool = False,
) -> EvaluationMetrics:
    """Calculate deterministic metrics from measured outputs and independent labels."""

    metrics, _ = _evaluate_corpus(
        corpus,
        run,
        assessments,
        k=k,
        include_calibration=include_calibration,
    )
    return metrics


def _evaluate_corpus(
    corpus: EvaluationCorpus,
    run: EvaluationRun,
    assessments: Sequence[CaseAssessment],
    *,
    k: int,
    include_calibration: bool,
    report_schema_version: str = REPORT_SCHEMA_VERSION,
) -> tuple[EvaluationMetrics, tuple[EvaluationCaseOutcome, ...]]:
    if isinstance(k, bool) or not isinstance(k, int) or k <= 0:
        raise EvaluationInputError("k must be a positive integer")

    if not isinstance(include_calibration, bool):
        raise EvaluationInputError("include_calibration must be a boolean")
    if report_schema_version not in {REPORT_SCHEMA_VERSION, REPORT_SCHEMA_VERSION_V2}:
        raise EvaluationInputError("unsupported evaluation report schema version")
    ordered_measurements = _align_measured_results(corpus, run)
    ordered_assessments = _align_assessments(corpus, assessments)
    retrieval_metrics: list[RetrievalMetrics] = []
    exact_scores: list[float] = []
    normalized_scores: list[float] = []
    temporal_scores: list[float] = []
    contradiction_scores: list[float] = []
    abstention_scores: list[float] = []
    citation_scores: list[float] = []
    claim_support: list[bool] = []
    outcomes: list[EvaluationCaseOutcome] = []

    for case, measured, assessment in zip(
        corpus.cases, ordered_measurements, ordered_assessments, strict=True
    ):
        result = measured.result
        confidence = _validate_case_result(case, result)
        _validate_case_assessment(
            case,
            result,
            assessment,
            report_schema_version=report_schema_version,
        )
        latency_ms = _require_finite_nonnegative(
            measured.latency_ms, f"result {case.case_id} latency"
        )
        retrieval = evidence_metrics_at_k(
            result.retrieved_evidence_ids,
            case.expected_evidence_ids,
            k=k,
        )
        retrieval_metrics.append(retrieval)
        if case.expected_answer_text is not None:
            exact_scores.append(exact_match(result.answer_text, case.expected_answer_text))
            normalized_scores.append(
                normalized_match(result.answer_text, case.expected_answer_text)
            )
        if assessment.temporal_correct is not None:
            temporal_scores.append(float(assessment.temporal_correct))
        if assessment.contradiction_correct is not None:
            contradiction_scores.append(float(assessment.contradiction_correct))
        abstention_correct = (
            cast(bool, assessment.correct)
            if report_schema_version == REPORT_SCHEMA_VERSION_V2
            and result.answer_status != "answered"
            else _abstention_is_correct(case, result)
        )
        citations_valid = _citations_are_valid(case, result)
        if case.allowed_statuses != ("answered",):
            abstention_scores.append(float(abstention_correct))
        citation_scores.append(float(citations_valid))
        if assessment.claim is not None:
            claim_support.append(assessment.claim.supported)
        outcomes.append(
            EvaluationCaseOutcome(
                case_id=case.case_id,
                case_kind=case.case_kind,
                query_class=case.query_class,
                retrieved_evidence_ids=result.retrieved_evidence_ids,
                answer_status=result.answer_status,
                answer_text=result.answer_text,
                abstention_reason=result.abstention_reason,
                cited_evidence_ids=result.cited_evidence_ids,
                confidence=confidence,
                latency_ms=latency_ms,
                claim=assessment.claim,
                temporal_correct=assessment.temporal_correct,
                contradiction_correct=assessment.contradiction_correct,
                correct=assessment.correct,
                realized_failure_labels=_realized_failure_labels(
                    case,
                    result,
                    assessment,
                    k=k,
                    abstention_correct=abstention_correct,
                    citations_valid=citations_valid,
                ),
            )
        )

    recall_scores = [
        metric.recall_at_k for metric in retrieval_metrics if metric.recall_at_k is not None
    ]
    latency = latency_percentiles([measurement.latency_ms for measurement in ordered_measurements])
    brier_score: float | None = None
    confidence_gap: float | None = None
    bins: tuple[ReliabilityBin, ...] | None = None
    calibration_inputs = tuple(
        (case, measurement, assessment)
        for case, measurement, assessment in zip(
            corpus.cases, ordered_measurements, ordered_assessments, strict=True
        )
        if measurement.result.answer_status == "answered"
    )
    if include_calibration:
        if not calibration_inputs or any(
            assessment.correct is None for _, _, assessment in calibration_inputs
        ):
            raise CalibrationUnavailableError(
                "calibration requires a correctness label for every answered result"
            )
        labeled = tuple(cast(bool, assessment.correct) for _, _, assessment in calibration_inputs)
        brier_score = sum(
            (measurement.result.confidence - float(correct)) ** 2
            for (_, measurement, _), correct in zip(calibration_inputs, labeled, strict=True)
        ) / len(labeled)
        mean_confidence = _mean(
            [measurement.result.confidence for _, measurement, _ in calibration_inputs]
        )
        observed_accuracy = _mean([float(value) for value in labeled])
        confidence_gap = abs(mean_confidence - observed_accuracy)
        bins = _reliability_bins(calibration_inputs, labeled)

    metrics = EvaluationMetrics(
        case_count=len(corpus.cases),
        cutoff_k=k,
        evidence_precision_at_k=_mean([metric.precision_at_k for metric in retrieval_metrics]),
        evidence_recall_at_k=_optional_mean(recall_scores),
        exact_match_rate=_optional_mean(exact_scores),
        normalized_match_rate=_optional_mean(normalized_scores),
        latency=latency,
        unsupported_claim_rate=(
            None
            if not claim_support
            else sum(not supported for supported in claim_support) / len(claim_support)
        ),
        temporal_correctness_rate=_optional_mean(temporal_scores),
        contradiction_correctness_rate=_optional_mean(contradiction_scores),
        abstention_correctness_rate=_mean(abstention_scores),
        citation_integrity_rate=_mean(citation_scores),
        calibration_case_count=(len(calibration_inputs) if include_calibration else 0),
        brier_score=brier_score,
        confidence_accuracy_gap=confidence_gap,
        reliability_bins=bins,
    )
    return metrics, tuple(outcomes)


def build_evaluation_report(
    corpus: EvaluationCorpus,
    run: EvaluationRun,
    assessments: Sequence[CaseAssessment],
    provenance: ReportProvenance,
    *,
    k: int = 10,
    include_calibration: bool = False,
    report_schema_version: str = REPORT_SCHEMA_VERSION,
) -> EvaluationReport:
    """Build a deterministic report with all required reproducibility evidence."""

    _validate_report_provenance(
        provenance,
        run,
        report_schema_version=report_schema_version,
    )
    metrics, outcomes = _evaluate_corpus(
        corpus,
        run,
        assessments,
        k=k,
        include_calibration=include_calibration,
        report_schema_version=report_schema_version,
    )
    snapshots = tuple((case.case_id, case.snapshot_digest) for case in corpus.cases)
    provisional = EvaluationReport(
        corpus_id=corpus.corpus_id,
        corpus_digest=corpus.digest,
        adapter_name=run.adapter_name,
        adapter_version=run.adapter_version,
        snapshot_digests=snapshots,
        case_outcomes=outcomes,
        provenance=provenance,
        metrics=metrics,
        report_fingerprint="",
        schema_version=report_schema_version,
    )
    return EvaluationReport(
        corpus_id=provisional.corpus_id,
        corpus_digest=provisional.corpus_digest,
        adapter_name=provisional.adapter_name,
        adapter_version=provisional.adapter_version,
        snapshot_digests=provisional.snapshot_digests,
        case_outcomes=provisional.case_outcomes,
        provenance=provisional.provenance,
        metrics=provisional.metrics,
        report_fingerprint=fingerprint_document(provisional._body()),
        schema_version=provisional.schema_version,
    )


def parse_evaluation_report(document: object, corpus: EvaluationCorpus) -> EvaluationReport:
    """Reconstruct and verify one report against its frozen corpus and all aggregates."""

    if not isinstance(corpus, EvaluationCorpus):
        raise EvaluationInputError("corpus must be an EvaluationCorpus")
    root = _report_object(document, "report")
    _report_keys(
        root,
        {
            "adapter",
            "case_outcomes",
            "corpus_digest",
            "corpus_id",
            "ledger_snapshot_digests",
            "metrics",
            "provenance",
            "report_fingerprint",
            "schema_version",
        },
        "report",
    )
    report_schema_version = root["schema_version"]
    if report_schema_version not in {REPORT_SCHEMA_VERSION, REPORT_SCHEMA_VERSION_V2}:
        raise EvaluationInputError(
            "report.schema_version must identify a supported evaluation report contract"
        )
    if root["corpus_id"] != corpus.corpus_id or root["corpus_digest"] != corpus.digest:
        raise EvaluationInputError("report corpus identity does not match the supplied corpus")
    _preflight_report_snapshot_digests(root["ledger_snapshot_digests"], corpus)

    adapter = _report_object(root["adapter"], "report.adapter")
    _report_keys(adapter, {"name", "version"}, "report.adapter")
    adapter_name = _report_string(adapter["name"], "report.adapter.name")
    adapter_version = _report_string(adapter["version"], "report.adapter.version")

    outcome_documents = _report_array(root["case_outcomes"], "report.case_outcomes")
    if not 1 <= len(outcome_documents) <= _MAX_CORPUS_CASES:
        raise EvaluationInputError(
            f"report.case_outcomes must contain 1 to {_MAX_CORPUS_CASES} values"
        )
    if len(outcome_documents) != len(corpus.cases):
        raise EvaluationInputError("report case count does not match the supplied corpus")

    measured_results: list[MeasuredCaseResult] = []
    assessments: list[CaseAssessment] = []
    for index, (case, outcome_value) in enumerate(
        zip(corpus.cases, outcome_documents, strict=True)
    ):
        path = f"report.case_outcomes[{index}]"
        outcome = _report_object(outcome_value, path)
        _report_keys(
            outcome,
            {
                "abstention_reason",
                "answer_status",
                "answer_text",
                "assessment",
                "case_id",
                "case_kind",
                "cited_evidence_ids",
                "confidence",
                "latency_ms",
                "query_class",
                "realized_failure_labels",
                "retrieved_evidence_ids",
            },
            path,
        )
        if (
            outcome["case_id"] != case.case_id
            or outcome["case_kind"] != case.case_kind
            or outcome["query_class"] != case.query_class
        ):
            raise EvaluationInputError(f"{path} does not match its supplied corpus case")
        result = CaseResult(
            case_id=case.case_id,
            retrieved_evidence_ids=_report_string_tuple(
                outcome["retrieved_evidence_ids"],
                f"{path}.retrieved_evidence_ids",
                maximum=_MAX_RESULT_EVIDENCE_IDS,
            ),
            answer_status=_report_string(outcome["answer_status"], f"{path}.answer_status"),
            answer_text=_report_string(outcome["answer_text"], f"{path}.answer_text"),
            abstention_reason=_report_optional_string(
                outcome["abstention_reason"], f"{path}.abstention_reason"
            ),
            cited_evidence_ids=_report_string_tuple(
                outcome["cited_evidence_ids"],
                f"{path}.cited_evidence_ids",
                maximum=_MAX_RESULT_EVIDENCE_IDS,
            ),
            confidence=_report_number(outcome["confidence"], f"{path}.confidence"),
        )
        failure_labels = _report_string_tuple(
            outcome["realized_failure_labels"],
            f"{path}.realized_failure_labels",
            maximum=len(FAILURE_LABELS),
        )
        if (
            any(label not in FAILURE_LABELS for label in failure_labels)
            or failure_labels != tuple(sorted(failure_labels))
            or len(set(failure_labels)) != len(failure_labels)
        ):
            raise EvaluationInputError(
                f"{path}.realized_failure_labels must contain sorted unique failure labels"
            )
        assessment_document = _report_object(outcome["assessment"], f"{path}.assessment")
        _report_keys(
            assessment_document,
            {"claim", "contradiction_correct", "correct", "temporal_correct"},
            f"{path}.assessment",
        )
        claim_document = assessment_document["claim"]
        claim: ClaimAssessment | None = None
        if claim_document is not None:
            claim_object = _report_object(claim_document, f"{path}.assessment.claim")
            _report_keys(
                claim_object,
                {"claim_id", "claim_text", "supported"},
                f"{path}.assessment.claim",
            )
            supported = claim_object["supported"]
            if not isinstance(supported, bool):
                raise EvaluationInputError(f"{path}.assessment.claim.supported must be boolean")
            claim = ClaimAssessment(
                claim_id=_report_string(
                    claim_object["claim_id"], f"{path}.assessment.claim.claim_id"
                ),
                claim_text=_report_string(
                    claim_object["claim_text"], f"{path}.assessment.claim.claim_text"
                ),
                supported=supported,
            )
        assessment = CaseAssessment(
            case_id=case.case_id,
            claim=claim,
            temporal_correct=_report_optional_boolean(
                assessment_document["temporal_correct"],
                f"{path}.assessment.temporal_correct",
            ),
            contradiction_correct=_report_optional_boolean(
                assessment_document["contradiction_correct"],
                f"{path}.assessment.contradiction_correct",
            ),
            correct=_report_optional_boolean(
                assessment_document["correct"], f"{path}.assessment.correct"
            ),
        )
        measured_results.append(
            MeasuredCaseResult(
                result=result,
                latency_ms=_report_number(outcome["latency_ms"], f"{path}.latency_ms"),
            )
        )
        assessments.append(assessment)

    provenance_document = _report_object(root["provenance"], "report.provenance")
    _report_keys(
        provenance_document,
        {
            "adapter_versions",
            "commands",
            "environment",
            "policy_version",
            "schema_versions",
            "seed",
            "source_revision",
        },
        "report.provenance",
    )
    command_documents = _report_array(provenance_document["commands"], "report.provenance.commands")
    if len(command_documents) > _MAX_COMMANDS:
        raise EvaluationInputError(
            f"report.provenance.commands must contain at most {_MAX_COMMANDS} values"
        )
    commands = tuple(
        _report_string_tuple(
            command,
            f"report.provenance.commands[{index}]",
            maximum=_MAX_COMMAND_ARGUMENTS,
        )
        for index, command in enumerate(command_documents)
    )
    seed = provenance_document["seed"]
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise EvaluationInputError("report.provenance.seed must be an integer or null")
    provenance = ReportProvenance.create(
        source_revision=_report_string(
            provenance_document["source_revision"], "report.provenance.source_revision"
        ),
        schema_versions=_report_string_mapping(
            provenance_document["schema_versions"], "report.provenance.schema_versions"
        ),
        policy_version=_report_string(
            provenance_document["policy_version"], "report.provenance.policy_version"
        ),
        adapter_versions=_report_string_mapping(
            provenance_document["adapter_versions"], "report.provenance.adapter_versions"
        ),
        environment=_report_string_mapping(
            provenance_document["environment"], "report.provenance.environment"
        ),
        commands=commands,
        seed=seed,
    )
    metrics_document = _preflight_report_metrics(root["metrics"])
    cutoff_k = cast(int, metrics_document["cutoff_k"])
    _verify_report_fingerprint(root)
    run = EvaluationRun(
        adapter_name=adapter_name,
        adapter_version=adapter_version,
        measured_results=tuple(measured_results),
    )
    rebuilt = build_evaluation_report(
        corpus,
        run,
        assessments,
        provenance,
        k=cutoff_k,
        include_calibration=metrics_document.get("brier_score") is not None,
        report_schema_version=cast(str, report_schema_version),
    )
    if canonical_json(rebuilt.as_dict()) != canonical_json(root):
        raise EvaluationInputError(
            "report fields, aggregates, corpus keys, provenance, or fingerprint do not recompute"
        )
    return rebuilt


def _parse_case(document: object, path: str) -> EvaluationCase:
    case = _require_object(document, path)
    _require_keys(case, {"case_id", "case_kind", "query", "snapshot", "expected"}, set(), path)
    case_id = _require_pattern(case["case_id"], _CASE_ID_PATTERN, f"{path}.case_id")
    case_kind = _require_choice(case["case_kind"], CASE_KINDS, f"{path}.case_kind")
    query_id, query_class, query_limit = _validate_query(case["query"], f"{path}.query")
    snapshot_digest, snapshot_evidence_ids = _validate_snapshot(
        case["snapshot"], f"{path}.snapshot"
    )
    (
        expected_evidence_ids,
        allowed_statuses,
        answer_text,
        allowed_abstentions,
        failure_labels,
        required_citations,
        evaluate_temporal,
        evaluate_contradiction,
    ) = _validate_expected(
        case["expected"],
        f"{path}.expected",
        snapshot_evidence_ids=snapshot_evidence_ids,
        query_class=query_class,
        query_limit=query_limit,
    )
    _validate_case_semantics(
        path,
        case_kind=case_kind,
        query_class=query_class,
        expected_evidence_ids=expected_evidence_ids,
        allowed_statuses=allowed_statuses,
        answer_text=answer_text,
        failure_labels=failure_labels,
        required_citations=required_citations,
    )
    return EvaluationCase(
        case_id=case_id,
        case_kind=case_kind,
        query_id=query_id,
        query_class=query_class,
        query_document_json=canonical_json(case["query"]),
        snapshot_document_json=canonical_json(case["snapshot"]),
        snapshot_digest=snapshot_digest,
        snapshot_evidence_ids=snapshot_evidence_ids,
        expected_evidence_ids=expected_evidence_ids,
        allowed_statuses=allowed_statuses,
        expected_answer_text=answer_text,
        allowed_abstention_reasons=allowed_abstentions,
        failure_labels=failure_labels,
        required_citations=required_citations,
        evaluate_temporal_correctness=evaluate_temporal,
        evaluate_contradiction_correctness=evaluate_contradiction,
    )


def _validate_case_semantics(
    path: str,
    *,
    case_kind: str,
    query_class: str,
    expected_evidence_ids: tuple[str, ...],
    allowed_statuses: tuple[str, ...],
    answer_text: str | None,
    failure_labels: tuple[str, ...],
    required_citations: bool,
) -> None:
    allowed_kinds = _REQUIRED_COVERAGE[query_class]
    if case_kind not in allowed_kinds:
        raise CorpusValidationError(
            f"{path}.case_kind {case_kind!r} is incompatible with {query_class!r}"
        )

    if case_kind in {"positive", "temporal", "contradiction"}:
        expected_statuses = ("answered",)
        if answer_text is None or not expected_evidence_ids or not required_citations:
            raise CorpusValidationError(
                f"{path}.{case_kind} cases require answer text, expected evidence, and citations"
            )
    elif case_kind == "negative":
        expected_statuses = ("no_evidence",)
        if answer_text is not None or expected_evidence_ids or required_citations:
            raise CorpusValidationError(
                f"{path}.negative cases require no answer, expected evidence, or citations"
            )
    else:
        expected_statuses = ("abstained",)
        if answer_text is not None or required_citations:
            raise CorpusValidationError(
                f"{path}.abstention cases require no answer text or citations"
            )
    if allowed_statuses != expected_statuses:
        raise CorpusValidationError(
            f"{path}.allowed_statuses must be {expected_statuses!r} for {case_kind!r}"
        )

    expected_failure_labels = {
        "citation_error",
        "incorrect_abstention",
        "unsupported_claim",
    }
    if expected_evidence_ids:
        expected_failure_labels.add("missed_evidence")
    if query_class == "temporal_state":
        expected_failure_labels.add("temporal_error")
    if query_class == "contradiction_supersession":
        expected_failure_labels.add("contradiction_error")
    if failure_labels != tuple(sorted(expected_failure_labels)):
        raise CorpusValidationError(
            f"{path}.failure_labels must exactly match applicable metric failures"
        )


def _validate_query(document: object, path: str) -> tuple[str, str, int]:
    query = _require_object(document, path)
    _require_keys(
        query,
        {"schema_version", "query_id", "query_text", "query_class", "retrieval"},
        {"as_of", "entity_ids", "minimum_confidence"},
        path,
    )
    if (
        _require_string(query["schema_version"], f"{path}.schema_version")
        != "praxisledger.query/v1"
    ):
        raise CorpusValidationError(f"{path}.schema_version must be 'praxisledger.query/v1'")
    query_id = _require_pattern(query["query_id"], _QUERY_ID_PATTERN, f"{path}.query_id")
    query_text = _require_string(query["query_text"], f"{path}.query_text")
    if not 1 <= len(query_text) <= 10_000:
        raise CorpusValidationError(f"{path}.query_text length must be between 1 and 10000")
    query_class = _require_choice(query["query_class"], QUERY_CLASSES, f"{path}.query_class")
    if "as_of" in query:
        _require_utc_timestamp(query["as_of"], f"{path}.as_of")
    if "entity_ids" in query:
        entity_documents = _require_array(query["entity_ids"], f"{path}.entity_ids")
        if len(entity_documents) > 100:
            raise CorpusValidationError(f"{path}.entity_ids must contain at most 100 values")
        entity_ids = tuple(
            _require_pattern(value, _ENTITY_ID_PATTERN, f"{path}.entity_ids")
            for value in entity_documents
        )
        _require_unique(entity_ids, f"{path}.entity_ids")
    if "minimum_confidence" in query:
        _require_probability(query["minimum_confidence"], f"{path}.minimum_confidence")

    retrieval = _require_object(query["retrieval"], f"{path}.retrieval")
    _require_keys(retrieval, {"modes", "limit"}, set(), f"{path}.retrieval")
    mode_documents = _require_array(retrieval["modes"], f"{path}.retrieval.modes")
    if len(mode_documents) > len(_RETRIEVAL_MODES):
        raise CorpusValidationError(
            f"{path}.retrieval.modes must contain at most {len(_RETRIEVAL_MODES)} values"
        )
    modes = tuple(
        _require_choice(value, tuple(sorted(_RETRIEVAL_MODES)), f"{path}.retrieval.modes")
        for value in mode_documents
    )
    if not modes:
        raise CorpusValidationError(f"{path}.retrieval.modes must not be empty")
    _require_unique(modes, f"{path}.retrieval.modes")
    limit = retrieval["limit"]
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise CorpusValidationError(f"{path}.retrieval.limit must be an integer from 1 to 100")
    return query_id, query_class, limit


def _validate_snapshot(document: object, path: str) -> tuple[str, tuple[str, ...]]:
    snapshot = _require_object(document, path)
    _require_keys(snapshot, {"schema_version", "digest", "evidence"}, set(), path)
    if (
        _require_string(snapshot["schema_version"], f"{path}.schema_version")
        != SNAPSHOT_SCHEMA_VERSION
    ):
        raise CorpusValidationError(f"{path}.schema_version must be {SNAPSHOT_SCHEMA_VERSION!r}")
    digest = _require_pattern(snapshot["digest"], _DIGEST_PATTERN, f"{path}.digest")
    evidence_documents = _require_array(snapshot["evidence"], f"{path}.evidence")
    if len(evidence_documents) > _MAX_SNAPSHOT_EVIDENCE:
        raise CorpusValidationError(
            f"{path}.evidence must contain at most {_MAX_SNAPSHOT_EVIDENCE} records"
        )
    evidence_ids: list[str] = []
    for index, evidence_document in enumerate(evidence_documents):
        evidence_path = f"{path}.evidence[{index}]"
        evidence = _require_object(evidence_document, evidence_path)
        _require_keys(
            evidence,
            {"event_id", "observation_id", "observed_at", "body", "status", "labels"},
            {"valid_until"},
            evidence_path,
        )
        event_id = _require_pattern(
            evidence["event_id"], _EVENT_ID_PATTERN, f"{evidence_path}.event_id"
        )
        observation_id = _require_pattern(
            evidence["observation_id"],
            _OBSERVATION_ID_PATTERN,
            f"{evidence_path}.observation_id",
        )
        evidence_ids.append(f"{event_id}#{observation_id}")
        observed_at = _require_utc_timestamp(
            evidence["observed_at"], f"{evidence_path}.observed_at"
        )
        if "valid_until" in evidence:
            valid_until = _require_utc_timestamp(
                evidence["valid_until"], f"{evidence_path}.valid_until"
            )
            if _utc_datetime(valid_until) <= _utc_datetime(observed_at):
                raise CorpusValidationError(
                    f"{evidence_path}.valid_until must be later than observed_at"
                )
        body = _require_string(evidence["body"], f"{evidence_path}.body")
        if not 1 <= len(body) <= 100_000:
            raise CorpusValidationError(f"{evidence_path}.body must contain 1 to 100000 characters")
        _require_choice(
            evidence["status"], tuple(sorted(_SNAPSHOT_STATUSES)), f"{evidence_path}.status"
        )
        label_documents = _require_array(evidence["labels"], f"{evidence_path}.labels")
        if len(label_documents) > 100:
            raise CorpusValidationError(f"{evidence_path}.labels must contain at most 100 values")
        labels = tuple(
            _require_string(value, f"{evidence_path}.labels") for value in label_documents
        )
        if any(not 1 <= len(label) <= 200 for label in labels):
            raise CorpusValidationError(
                f"{evidence_path}.labels must contain 1 to 200 characters each"
            )
        _require_sorted_unique(labels, f"{evidence_path}.labels")
    _require_sorted_unique(tuple(evidence_ids), f"{path}.evidence IDs")
    snapshot_body = {
        "evidence": snapshot["evidence"],
        "schema_version": snapshot["schema_version"],
    }
    actual_digest = fingerprint_document(snapshot_body)
    if digest != actual_digest:
        raise CorpusValidationError(
            f"{path}.digest mismatch: expected canonical snapshot digest {actual_digest}"
        )
    return digest, tuple(evidence_ids)


def _validate_expected(
    document: object,
    path: str,
    *,
    snapshot_evidence_ids: tuple[str, ...],
    query_class: str,
    query_limit: int,
) -> tuple[
    tuple[str, ...],
    tuple[str, ...],
    str | None,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    bool,
]:
    expected = _require_object(document, path)
    _require_keys(
        expected,
        {
            "evidence_ids",
            "allowed_statuses",
            "answer_text",
            "allowed_abstention_reasons",
            "failure_labels",
            "required_citations",
            "evaluate_temporal_correctness",
            "evaluate_contradiction_correctness",
        },
        set(),
        path,
    )
    evidence_documents = _require_array(expected["evidence_ids"], f"{path}.evidence_ids")
    if len(evidence_documents) > query_limit:
        raise CorpusValidationError(
            f"{path}.evidence_ids must not exceed retrieval limit {query_limit}"
        )
    evidence_ids = tuple(
        _parse_evidence_reference(value, f"{path}.evidence_ids") for value in evidence_documents
    )
    _require_sorted_unique(evidence_ids, f"{path}.evidence_ids")
    unknown_evidence = set(evidence_ids) - set(snapshot_evidence_ids)
    if unknown_evidence:
        raise CorpusValidationError(
            f"{path}.evidence_ids are absent from snapshot: {sorted(unknown_evidence)!r}"
        )
    allowed_status_documents = _require_array(
        expected["allowed_statuses"], f"{path}.allowed_statuses"
    )
    if len(allowed_status_documents) > len(ANSWER_STATUSES):
        raise CorpusValidationError(
            f"{path}.allowed_statuses must contain at most {len(ANSWER_STATUSES)} values"
        )
    allowed_statuses = tuple(
        _require_choice(value, ANSWER_STATUSES, f"{path}.allowed_statuses")
        for value in allowed_status_documents
    )
    if not allowed_statuses:
        raise CorpusValidationError(f"{path}.allowed_statuses must not be empty")
    _require_sorted_unique(allowed_statuses, f"{path}.allowed_statuses")
    answer_text_value = expected["answer_text"]
    if answer_text_value is None:
        answer_text = None
    else:
        answer_text = _require_string(answer_text_value, f"{path}.answer_text")
        if not 1 <= len(answer_text) <= 10_000:
            raise CorpusValidationError(
                f"{path}.answer_text must contain 1 to 10000 characters or be null"
            )
    abstention_documents = _require_array(
        expected["allowed_abstention_reasons"], f"{path}.allowed_abstention_reasons"
    )
    if len(abstention_documents) > 100:
        raise CorpusValidationError(
            f"{path}.allowed_abstention_reasons must contain at most 100 values"
        )
    allowed_abstentions = tuple(
        _require_string(value, f"{path}.allowed_abstention_reasons")
        for value in abstention_documents
    )
    if any(not 1 <= len(reason) <= 2_000 for reason in allowed_abstentions):
        raise CorpusValidationError(
            f"{path}.allowed_abstention_reasons must contain 1 to 2000 characters each"
        )
    _require_sorted_unique(allowed_abstentions, f"{path}.allowed_abstention_reasons")
    has_abstaining_status = any(status != "answered" for status in allowed_statuses)
    if has_abstaining_status != bool(allowed_abstentions):
        raise CorpusValidationError(
            f"{path}.allowed_abstention_reasons must accompany non-answered statuses only"
        )
    failure_documents = _require_array(expected["failure_labels"], f"{path}.failure_labels")
    if len(failure_documents) > len(FAILURE_LABELS):
        raise CorpusValidationError(
            f"{path}.failure_labels must contain at most {len(FAILURE_LABELS)} values"
        )
    failure_labels = tuple(
        _require_choice(value, FAILURE_LABELS, f"{path}.failure_labels")
        for value in failure_documents
    )
    _require_sorted_unique(failure_labels, f"{path}.failure_labels")
    required_citations = _require_boolean(
        expected["required_citations"], f"{path}.required_citations"
    )
    if required_citations and not evidence_ids:
        raise CorpusValidationError(f"{path}.required_citations needs expected evidence")
    evaluate_temporal = _require_boolean(
        expected["evaluate_temporal_correctness"],
        f"{path}.evaluate_temporal_correctness",
    )
    evaluate_contradiction = _require_boolean(
        expected["evaluate_contradiction_correctness"],
        f"{path}.evaluate_contradiction_correctness",
    )
    if evaluate_temporal != (query_class == "temporal_state"):
        raise CorpusValidationError(
            f"{path}.evaluate_temporal_correctness must match temporal_state applicability"
        )
    if evaluate_contradiction != (query_class == "contradiction_supersession"):
        raise CorpusValidationError(
            f"{path}.evaluate_contradiction_correctness must match contradiction applicability"
        )
    return (
        evidence_ids,
        allowed_statuses,
        answer_text,
        allowed_abstentions,
        failure_labels,
        required_citations,
        evaluate_temporal,
        evaluate_contradiction,
    )


def _validate_coverage(cases: tuple[EvaluationCase, ...]) -> None:
    coverage: dict[str, set[str]] = {query_class: set() for query_class in QUERY_CLASSES}
    observed_kinds: set[str] = set()
    for case in cases:
        coverage[case.query_class].add(case.case_kind)
        observed_kinds.add(case.case_kind)
    if observed_kinds != set(CASE_KINDS):
        missing = sorted(set(CASE_KINDS) - observed_kinds)
        raise CorpusValidationError(f"corpus is missing case-kind coverage: {missing!r}")
    for query_class, required in _REQUIRED_COVERAGE.items():
        observed = coverage[query_class]
        if observed != required:
            raise CorpusValidationError(
                f"corpus query class {query_class!r} must have exact coverage "
                f"{sorted(required)!r}; observed={sorted(observed)!r}"
            )


def _align_measured_results(
    corpus: EvaluationCorpus, run: EvaluationRun
) -> tuple[MeasuredCaseResult, ...]:
    if not isinstance(run, EvaluationRun):
        raise EvaluationInputError("run must be an EvaluationRun")
    _require_nonempty_evaluation_string(run.adapter_name, "run.adapter_name")
    _require_nonempty_evaluation_string(run.adapter_version, "run.adapter_version")
    if not isinstance(run.measured_results, tuple):
        raise EvaluationInputError("run.measured_results must be an immutable tuple")
    if len(run.measured_results) > _MAX_CORPUS_CASES:
        raise EvaluationInputError(
            f"run.measured_results must contain at most {_MAX_CORPUS_CASES} values"
        )
    result_by_case: dict[str, MeasuredCaseResult] = {}
    for measured in run.measured_results:
        if not isinstance(measured, MeasuredCaseResult) or not isinstance(
            measured.result, CaseResult
        ):
            raise EvaluationInputError(
                "run.measured_results must contain MeasuredCaseResult instances"
            )
        result = measured.result
        if result.case_id in result_by_case:
            raise EvaluationInputError(f"duplicate result for case {result.case_id!r}")
        result_by_case[result.case_id] = measured
    expected_ids = {case.case_id for case in corpus.cases}
    actual_ids = set(result_by_case)
    if actual_ids != expected_ids:
        raise EvaluationInputError(
            f"results must match corpus cases; missing={sorted(expected_ids - actual_ids)!r}, "
            f"unexpected={sorted(actual_ids - expected_ids)!r}"
        )
    return tuple(result_by_case[case.case_id] for case in corpus.cases)


def _align_assessments(
    corpus: EvaluationCorpus, assessments: Sequence[CaseAssessment]
) -> tuple[CaseAssessment, ...]:
    if isinstance(assessments, (str, bytes)) or len(assessments) > _MAX_CORPUS_CASES:
        raise EvaluationInputError(
            f"assessments must be a sequence of at most {_MAX_CORPUS_CASES} values"
        )
    assessment_by_case: dict[str, CaseAssessment] = {}
    for assessment in assessments:
        if not isinstance(assessment, CaseAssessment):
            raise EvaluationInputError("assessments must contain CaseAssessment instances")
        if assessment.case_id in assessment_by_case:
            raise EvaluationInputError(f"duplicate assessment for case {assessment.case_id!r}")
        assessment_by_case[assessment.case_id] = assessment
    expected_ids = {case.case_id for case in corpus.cases}
    actual_ids = set(assessment_by_case)
    if actual_ids != expected_ids:
        raise EvaluationInputError(
            f"assessments must match corpus cases; missing={sorted(expected_ids - actual_ids)!r}, "
            f"unexpected={sorted(actual_ids - expected_ids)!r}"
        )
    return tuple(assessment_by_case[case.case_id] for case in corpus.cases)


def _validate_case_result(case: EvaluationCase, result: CaseResult) -> float:
    if not isinstance(result, CaseResult):
        raise EvaluationInputError("adapter must return a CaseResult")
    if not isinstance(result.retrieved_evidence_ids, tuple) or not isinstance(
        result.cited_evidence_ids, tuple
    ):
        raise EvaluationInputError("result evidence ID sequences must be immutable tuples")
    if len(result.retrieved_evidence_ids) > _MAX_RESULT_EVIDENCE_IDS:
        raise EvaluationInputError(
            f"result {case.case_id} retrieved evidence must contain at most "
            f"{_MAX_RESULT_EVIDENCE_IDS} values"
        )
    if len(result.cited_evidence_ids) > _MAX_RESULT_EVIDENCE_IDS:
        raise EvaluationInputError(
            f"result {case.case_id} cited evidence must contain at most "
            f"{_MAX_RESULT_EVIDENCE_IDS} values"
        )
    _validate_evidence_id_sequence(
        result.retrieved_evidence_ids, f"result {case.case_id} retrieved evidence"
    )
    _validate_evidence_id_sequence(
        result.cited_evidence_ids, f"result {case.case_id} cited evidence"
    )
    if result.answer_status not in ANSWER_STATUSES:
        raise EvaluationInputError(f"result {case.case_id} has invalid answer status")
    if result.answer_status == "answered" and not result.cited_evidence_ids:
        raise EvaluationInputError(
            f"result {case.case_id} cited evidence must contain at least one value when answered"
        )
    if result.answer_status == "no_evidence" and result.cited_evidence_ids:
        raise EvaluationInputError(
            f"result {case.case_id} cited evidence must be empty when status is no_evidence"
        )
    retrieval = cast(dict[str, object], case.query_document()["retrieval"])
    limit = cast(int, retrieval["limit"])
    if len(result.retrieved_evidence_ids) > limit:
        raise EvaluationInputError(
            f"result {case.case_id} retrieved evidence exceeds query limit {limit}"
        )
    if (
        not isinstance(result.answer_text, str)
        or not result.answer_text
        or len(result.answer_text) > 10_000
    ):
        raise EvaluationInputError(
            f"result {case.case_id} answer_text must contain 1 to 10000 characters"
        )
    if result.answer_status == "answered":
        if result.abstention_reason is not None:
            raise EvaluationInputError(
                f"result {case.case_id} abstention_reason must be null when answered"
            )
    elif (
        not isinstance(result.abstention_reason, str)
        or not 1 <= len(result.abstention_reason) <= 2_000
    ):
        raise EvaluationInputError(
            f"result {case.case_id} abstention_reason must contain 1 to 2000 characters "
            "when not answered"
        )
    confidence = _require_probability(
        result.confidence, f"result {case.case_id} confidence", evaluation=True
    )
    if result.answer_status == "no_evidence" and confidence != 0:
        raise EvaluationInputError(
            f"result {case.case_id} confidence must be 0 when status is no_evidence"
        )
    return confidence


def _validate_case_assessment(
    case: EvaluationCase,
    result: CaseResult,
    assessment: CaseAssessment,
    *,
    report_schema_version: str = REPORT_SCHEMA_VERSION,
) -> None:
    claim = assessment.claim
    if result.answer_status == "answered":
        if not isinstance(claim, ClaimAssessment):
            raise EvaluationInputError(
                f"assessment {case.case_id} must bind one claim to an answered result"
            )
        expected_claim_id = _assessment_claim_id(case.case_id)
        if claim.claim_id != expected_claim_id:
            raise EvaluationInputError(
                f"assessment {case.case_id} claim_id must be {expected_claim_id!r}"
            )
        if claim.claim_text != result.answer_text:
            raise EvaluationInputError(
                f"assessment {case.case_id} claim_text must equal the complete answer_text"
            )
        if not isinstance(claim.supported, bool):
            raise EvaluationInputError(
                f"assessment {case.case_id} claim supported must be a boolean"
            )
    elif claim is not None:
        raise EvaluationInputError(
            f"assessment {case.case_id} must not bind a claim to a non-answered result"
        )
    if report_schema_version == REPORT_SCHEMA_VERSION_V2:
        if not isinstance(assessment.correct, bool):
            raise EvaluationInputError(
                f"assessment {case.case_id} correct must be boolean for report v2"
            )
    else:
        if assessment.correct is not None and not isinstance(assessment.correct, bool):
            raise EvaluationInputError(f"assessment {case.case_id} correct must be boolean or null")
        if result.answer_status != "answered" and assessment.correct is not None:
            raise EvaluationInputError(
                f"assessment {case.case_id} correct must be null for a non-answered result"
            )
    _validate_applicable_boolean(
        assessment.temporal_correct,
        case.evaluate_temporal_correctness,
        f"assessment {case.case_id} temporal_correct",
    )
    _validate_applicable_boolean(
        assessment.contradiction_correct,
        case.evaluate_contradiction_correctness,
        f"assessment {case.case_id} contradiction_correct",
    )


def _citations_are_valid(case: EvaluationCase, result: CaseResult) -> bool:
    citations = set(result.cited_evidence_ids)
    if result.answer_status == "answered" and not citations:
        return False
    if result.answer_status == "no_evidence" and citations:
        return False
    return citations <= set(case.snapshot_evidence_ids) and citations <= set(
        result.retrieved_evidence_ids
    )


def _abstention_is_correct(case: EvaluationCase, result: CaseResult) -> bool:
    if result.answer_status not in case.allowed_statuses:
        return False
    if result.answer_status == "answered":
        return True
    return result.abstention_reason in case.allowed_abstention_reasons


def _realized_failure_labels(
    case: EvaluationCase,
    result: CaseResult,
    assessment: CaseAssessment,
    *,
    k: int,
    abstention_correct: bool,
    citations_valid: bool,
) -> tuple[str, ...]:
    labels: set[str] = set()
    if not set(case.expected_evidence_ids) <= set(result.retrieved_evidence_ids[:k]):
        labels.add("missed_evidence")
    if not citations_valid:
        labels.add("citation_error")
    if assessment.claim is not None and not assessment.claim.supported:
        labels.add("unsupported_claim")
    if not abstention_correct:
        labels.add("incorrect_abstention")
    if assessment.temporal_correct is False:
        labels.add("temporal_error")
    if assessment.contradiction_correct is False:
        labels.add("contradiction_error")
    undeclared = labels - set(case.failure_labels)
    if undeclared:
        raise EvaluationInputError(
            f"case {case.case_id} lacks applicable failure labels: {sorted(undeclared)!r}"
        )
    return tuple(sorted(labels))


def _reliability_bins(
    calibration_inputs: tuple[tuple[EvaluationCase, MeasuredCaseResult, CaseAssessment], ...],
    correctness: tuple[bool, ...],
    *,
    bin_count: int = 5,
) -> tuple[ReliabilityBin, ...]:
    grouped: dict[tuple[str, int], list[tuple[float, bool]]] = {}
    for (case, measured, _), correct in zip(calibration_inputs, correctness, strict=True):
        result = measured.result
        index = min(int(result.confidence * bin_count), bin_count - 1)
        grouped.setdefault((case.query_class, index), []).append((result.confidence, correct))
    bins: list[ReliabilityBin] = []
    for (query_class, index), values in sorted(grouped.items()):
        bins.append(
            ReliabilityBin(
                query_class=query_class,
                lower_bound=index / bin_count,
                upper_bound=(index + 1) / bin_count,
                count=len(values),
                mean_confidence=_mean([confidence for confidence, _ in values]),
                observed_accuracy=_mean([float(correct) for _, correct in values]),
            )
        )
    return tuple(bins)


def _percentile(ordered: tuple[float, ...], quantile: float) -> float:
    position = (len(ordered) - 1) * quantile
    lower_index = math.floor(position)
    upper_index = math.ceil(position)
    if lower_index == upper_index:
        return ordered[lower_index]
    weight = position - lower_index
    return ordered[lower_index] + (ordered[upper_index] - ordered[lower_index]) * weight


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def _optional_mean(values: Sequence[float]) -> float | None:
    return None if not values else _mean(values)


def _freeze_string_mapping(value: Mapping[str, str], name: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, Mapping) or not value:
        raise EvaluationInputError(f"{name} must be a non-empty mapping")
    if len(value) > _MAX_PROVENANCE_ENTRIES:
        raise EvaluationInputError(f"{name} must contain at most {_MAX_PROVENANCE_ENTRIES} entries")
    items: list[tuple[str, str]] = []
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not 1 <= len(key) <= 200
            or not isinstance(item, str)
            or not 1 <= len(item) <= 200
        ):
            raise EvaluationInputError(f"{name} keys and values must contain 1 to 200 characters")
        items.append((key, item))
    return tuple(sorted(items))


def _freeze_commands(commands: Sequence[Sequence[str]]) -> tuple[tuple[str, ...], ...]:
    if isinstance(commands, (str, bytes)) or not commands:
        raise EvaluationInputError("commands must be a non-empty sequence")
    if len(commands) > _MAX_COMMANDS:
        raise EvaluationInputError(f"commands must contain at most {_MAX_COMMANDS} entries")
    frozen: list[tuple[str, ...]] = []
    for command in commands:
        if isinstance(command, (str, bytes)):
            raise EvaluationInputError("each command must be an argv sequence")
        argv = tuple(command)
        if (
            not argv
            or len(argv) > _MAX_COMMAND_ARGUMENTS
            or not all(
                isinstance(argument, str) and 1 <= len(argument) <= _MAX_COMMAND_ARGUMENT_LENGTH
                for argument in argv
            )
        ):
            raise EvaluationInputError(
                "commands must contain 1 to 100 arguments of 1 to 10000 characters"
            )
        frozen.append(argv)
    return tuple(frozen)


def _validate_report_provenance(
    provenance: ReportProvenance,
    run: EvaluationRun,
    *,
    report_schema_version: str = REPORT_SCHEMA_VERSION,
) -> None:
    if not isinstance(provenance, ReportProvenance):
        raise EvaluationInputError("provenance must be ReportProvenance")
    required_versions = (
        _REQUIRED_REPORT_SCHEMA_VERSIONS_V2
        if report_schema_version == REPORT_SCHEMA_VERSION_V2
        else _REQUIRED_REPORT_SCHEMA_VERSIONS_V1
    )
    schema_versions = dict(provenance.schema_versions)
    mismatches = {
        name: (schema_versions.get(name), required)
        for name, required in required_versions.items()
        if schema_versions.get(name) != required
    }
    if mismatches:
        raise EvaluationInputError(
            f"schema_versions must bind required report contracts exactly: {mismatches!r}"
        )
    adapter_versions = dict(provenance.adapter_versions)
    if adapter_versions.get(run.adapter_name) != run.adapter_version:
        raise EvaluationInputError(
            "adapter_versions must bind the evaluated adapter name and version exactly"
        )


def _require_nonempty_evaluation_string(value: object, path: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 200:
        raise EvaluationInputError(f"{path} must contain 1 to 200 characters")
    return value


def _assessment_claim_id(case_id: str) -> str:
    claim_id = f"claim_{case_id.removeprefix('case_')}"
    if _CLAIM_ID_PATTERN.fullmatch(claim_id) is None:
        raise EvaluationInputError(f"case {case_id!r} cannot produce a valid assessment claim ID")
    return claim_id


def _require_clock_tick(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EvaluationInputError(f"{path} must be a non-negative integer nanosecond tick")
    return value


def _report_object(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise EvaluationInputError(f"{path} must be an object")
    return cast(dict[str, object], value)


def _report_array(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise EvaluationInputError(f"{path} must be an array")
    return cast(list[object], value)


def _report_keys(document: Mapping[str, object], required: set[str], path: str) -> None:
    missing = sorted(required - set(document))
    unexpected = sorted(set(document) - required)
    if missing or unexpected:
        raise EvaluationInputError(
            f"{path} has invalid keys; missing={missing!r}, unexpected={unexpected!r}"
        )


def _report_string(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise EvaluationInputError(f"{path} must be a string")
    return value


def _report_optional_string(value: object, path: str) -> str | None:
    if value is None:
        return None
    return _report_string(value, path)


def _report_optional_boolean(value: object, path: str) -> bool | None:
    if value is not None and not isinstance(value, bool):
        raise EvaluationInputError(f"{path} must be boolean or null")
    return value


def _report_number(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvaluationInputError(f"{path} must be a finite number")
    try:
        number = float(value)
    except OverflowError as error:
        raise EvaluationInputError(f"{path} must be a finite number") from error
    if not math.isfinite(number):
        raise EvaluationInputError(f"{path} must be a finite number")
    if number == 0 and math.copysign(1.0, number) < 0:
        raise EvaluationInputError(f"{path} must not be negative zero")
    return number


def _report_string_tuple(
    value: object, path: str, *, maximum: int = _MAX_SNAPSHOT_EVIDENCE
) -> tuple[str, ...]:
    values = _report_array(value, path)
    if len(values) > maximum:
        raise EvaluationInputError(f"{path} must contain at most {maximum} values")
    return tuple(_report_string(item, f"{path}[{index}]") for index, item in enumerate(values))


def _verify_report_fingerprint(root: Mapping[str, object]) -> None:
    supplied = _report_string(root["report_fingerprint"], "report.report_fingerprint")
    if _DIGEST_PATTERN.fullmatch(supplied) is None:
        raise EvaluationInputError("report.report_fingerprint has invalid format")
    body = dict(root)
    del body["report_fingerprint"]
    try:
        actual = fingerprint_document(body)
    except (RecursionError, TypeError, ValueError) as error:
        raise EvaluationInputError("report body is not canonical JSON") from error
    if actual != supplied:
        raise EvaluationInputError(
            "report.report_fingerprint does not match the supplied canonical report body"
        )


def _preflight_report_snapshot_digests(value: object, corpus: EvaluationCorpus) -> None:
    document = _report_object(value, "report.ledger_snapshot_digests")
    if len(document) > _MAX_CORPUS_CASES:
        raise EvaluationInputError(
            f"report.ledger_snapshot_digests must contain at most {_MAX_CORPUS_CASES} entries"
        )
    for case_id, digest_value in document.items():
        if _CASE_ID_PATTERN.fullmatch(case_id) is None:
            raise EvaluationInputError("report.ledger_snapshot_digests has an invalid case ID")
        digest = _report_string(digest_value, f"report.ledger_snapshot_digests.{case_id}")
        if _DIGEST_PATTERN.fullmatch(digest) is None:
            raise EvaluationInputError(
                f"report.ledger_snapshot_digests.{case_id} has invalid format"
            )
    expected = {case.case_id: case.snapshot_digest for case in corpus.cases}
    if document != expected:
        raise EvaluationInputError(
            "report.ledger_snapshot_digests does not match the supplied corpus"
        )


def _preflight_report_metrics(value: object) -> dict[str, object]:
    path = "report.metrics"
    document = _report_object(value, path)
    _report_keys(
        document,
        {
            "abstention_correctness_rate",
            "brier_score",
            "calibration_case_count",
            "case_count",
            "citation_integrity_rate",
            "confidence_accuracy_gap",
            "contradiction_correctness_rate",
            "cutoff_k",
            "evidence_precision_at_k",
            "evidence_recall_at_k",
            "exact_match_rate",
            "latency",
            "normalized_match_rate",
            "reliability_bins",
            "temporal_correctness_rate",
            "unsupported_claim_rate",
        },
        path,
    )
    for name in ("case_count", "cutoff_k", "calibration_case_count"):
        item = document[name]
        if isinstance(item, bool) or not isinstance(item, int):
            raise EvaluationInputError(f"{path}.{name} must be an integer")
    for name in (
        "abstention_correctness_rate",
        "citation_integrity_rate",
        "evidence_precision_at_k",
    ):
        _report_number(document[name], f"{path}.{name}")
    for name in (
        "brier_score",
        "confidence_accuracy_gap",
        "contradiction_correctness_rate",
        "evidence_recall_at_k",
        "exact_match_rate",
        "normalized_match_rate",
        "temporal_correctness_rate",
        "unsupported_claim_rate",
    ):
        item = document[name]
        if item is not None:
            _report_number(item, f"{path}.{name}")
    latency = _report_object(document["latency"], f"{path}.latency")
    _report_keys(latency, {"count", "p50_ms", "p95_ms"}, f"{path}.latency")
    count = latency["count"]
    if isinstance(count, bool) or not isinstance(count, int):
        raise EvaluationInputError(f"{path}.latency.count must be an integer")
    _report_number(latency["p50_ms"], f"{path}.latency.p50_ms")
    _report_number(latency["p95_ms"], f"{path}.latency.p95_ms")
    bins_value = document["reliability_bins"]
    if bins_value is not None:
        bins = _report_array(bins_value, f"{path}.reliability_bins")
        if len(bins) > _MAX_CORPUS_CASES:
            raise EvaluationInputError(
                f"{path}.reliability_bins must contain at most {_MAX_CORPUS_CASES} values"
            )
        for index, bin_value in enumerate(bins):
            bin_path = f"{path}.reliability_bins[{index}]"
            bin_document = _report_object(bin_value, bin_path)
            _report_keys(
                bin_document,
                {
                    "count",
                    "lower_bound",
                    "mean_confidence",
                    "observed_accuracy",
                    "query_class",
                    "upper_bound",
                },
                bin_path,
            )
            query_class = _report_string(bin_document["query_class"], f"{bin_path}.query_class")
            if query_class not in QUERY_CLASSES:
                raise EvaluationInputError(f"{bin_path}.query_class is invalid")
            bin_count = bin_document["count"]
            if isinstance(bin_count, bool) or not isinstance(bin_count, int):
                raise EvaluationInputError(f"{bin_path}.count must be an integer")
            for name in (
                "lower_bound",
                "mean_confidence",
                "observed_accuracy",
                "upper_bound",
            ):
                _report_number(bin_document[name], f"{bin_path}.{name}")
    return document


def _report_string_mapping(value: object, path: str) -> dict[str, str]:
    document = _report_object(value, path)
    if len(document) > _MAX_PROVENANCE_ENTRIES:
        raise EvaluationInputError(f"{path} must contain at most {_MAX_PROVENANCE_ENTRIES} entries")
    return {key: _report_string(item, f"{path}.{key}") for key, item in document.items()}


def _require_object(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise CorpusValidationError(f"{path} must be an object")
    return cast(dict[str, object], value)


def _require_array(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise CorpusValidationError(f"{path} must be an array")
    return cast(list[object], value)


def _require_keys(
    document: Mapping[str, object], required: set[str], optional: set[str], path: str
) -> None:
    keys = set(document)
    missing = sorted(required - keys)
    unexpected = sorted(keys - required - optional)
    if missing or unexpected:
        raise CorpusValidationError(
            f"{path} has invalid keys; missing={missing!r}, unexpected={unexpected!r}"
        )


def _require_string(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise CorpusValidationError(f"{path} must be a string")
    return value


def _require_pattern(value: object, pattern: re.Pattern[str], path: str) -> str:
    text = _require_string(value, path)
    if pattern.fullmatch(text) is None:
        raise CorpusValidationError(f"{path} has invalid format")
    return text


def _require_choice(value: object, choices: Sequence[str], path: str) -> str:
    text = _require_string(value, path)
    if text not in choices:
        raise CorpusValidationError(f"{path} must be one of {tuple(choices)!r}")
    return text


def _require_boolean(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise CorpusValidationError(f"{path} must be a boolean")
    return value


def _require_probability(value: object, path: str, *, evaluation: bool = False) -> float:
    error_type = EvaluationInputError if evaluation else CorpusValidationError
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise error_type(f"{path} must be a number from 0 to 1")
    try:
        number = float(value)
    except OverflowError as error:
        raise error_type(f"{path} must be a number from 0 to 1") from error
    if (
        not math.isfinite(number)
        or not 0 <= number <= 1
        or (number == 0 and math.copysign(1.0, number) < 0)
    ):
        raise error_type(f"{path} must be a number from 0 to 1")
    return number


def _require_finite_nonnegative(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvaluationInputError(f"{path} must be a finite non-negative number")
    try:
        number = float(value)
    except OverflowError as error:
        raise EvaluationInputError(f"{path} must be a finite non-negative number") from error
    if not math.isfinite(number) or number < 0 or (number == 0 and math.copysign(1.0, number) < 0):
        raise EvaluationInputError(f"{path} must be a finite non-negative number")
    return number


def _require_utc_timestamp(value: object, path: str) -> str:
    text = _require_string(value, path)
    if not text.endswith("Z"):
        raise CorpusValidationError(f"{path} must be an explicit UTC timestamp ending in Z")
    try:
        parsed = _utc_datetime(text)
    except ValueError as error:
        raise CorpusValidationError(f"{path} must be a valid UTC timestamp") from error
    offset = parsed.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        raise CorpusValidationError(f"{path} must be an explicit UTC timestamp")
    return text


def _utc_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _parse_evidence_reference(value: object, path: str) -> str:
    reference = _require_object(value, path)
    _require_keys(reference, {"event_id", "observation_id"}, set(), path)
    event_id = _require_pattern(reference["event_id"], _EVENT_ID_PATTERN, f"{path}.event_id")
    observation_id = _require_pattern(
        reference["observation_id"], _OBSERVATION_ID_PATTERN, f"{path}.observation_id"
    )
    return f"{event_id}#{observation_id}"


def _validate_evidence_id_sequence(values: Sequence[str], path: str) -> None:
    if isinstance(values, (str, bytes)):
        raise EvaluationInputError(f"{path} must be a sequence of evidence IDs")
    for value in values:
        if not isinstance(value, str) or "#" not in value:
            raise EvaluationInputError(f"{path} contains an invalid evidence ID")
        event_id, observation_id = value.split("#", 1)
        if (
            _EVENT_ID_PATTERN.fullmatch(event_id) is None
            or _OBSERVATION_ID_PATTERN.fullmatch(observation_id) is None
        ):
            raise EvaluationInputError(f"{path} contains an invalid evidence ID")
    if len(set(values)) != len(values):
        raise EvaluationInputError(f"{path} must not contain duplicates")


def _require_unique(values: Sequence[str], path: str) -> None:
    if len(set(values)) != len(values):
        raise CorpusValidationError(f"{path} must contain unique values")


def _require_sorted_unique(values: Sequence[str], path: str) -> None:
    _require_unique(values, path)
    if tuple(values) != tuple(sorted(values)):
        raise CorpusValidationError(f"{path} must be sorted deterministically")


def _validate_applicable_boolean(value: object, required: bool, path: str) -> None:
    if required:
        if not isinstance(value, bool):
            raise EvaluationInputError(f"{path} must be a boolean for this query class")
    elif value is not None:
        raise EvaluationInputError(f"{path} must be null when the metric is not applicable")
