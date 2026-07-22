from pathlib import Path
from typing import cast

import pytest

import praxisledger

REPO_ROOT = Path(__file__).parents[2]


def _round_trip_artifact(store: praxisledger.ArtifactStore, data: bytes) -> bytes:
    return store.read(store.put(data).digest)


def test_embedded_sdk_exports_only_implemented_boundaries(tmp_path: Path) -> None:
    assert set(praxisledger.__all__) == {
        "ActiveConflict",
        "AnswerBasis",
        "AnswerEnvelope",
        "ArtifactAudit",
        "ArtifactAuditFinding",
        "ArtifactAuditLimitError",
        "ArtifactCorruptionError",
        "ArtifactDigestMismatchError",
        "ArtifactNotFoundError",
        "ArtifactProvenance",
        "ArtifactRecord",
        "ArtifactStore",
        "ArtifactStoreError",
        "ArtifactTooLargeError",
        "CalibrationUnavailableError",
        "CaseAssessment",
        "CaseResult",
        "ClaimAssessment",
        "ClaimConflict",
        "ContextRecord",
        "CorpusValidationError",
        "EvaluationAdapter",
        "EvaluationCase",
        "EvaluationCaseOutcome",
        "EvaluationCorpus",
        "EvaluationGatePolicy",
        "EvaluationGateResult",
        "EvaluationInputError",
        "EvaluationMetrics",
        "EvaluationReport",
        "EvaluationRun",
        "EvaluationSuite",
        "EvaluationTask",
        "EvidenceEventRecord",
        "EvidenceReference",
        "EventSource",
        "ExactSelector",
        "FilesystemArtifactStore",
        "GateCheck",
        "GraphError",
        "GraphProjectionReceipt",
        "GraphProjectionState",
        "GraphResourceLimitError",
        "GraphRevisionMismatchError",
        "GraphSnapshot",
        "GraphStorageError",
        "GraphValidationError",
        "IndexReceipt",
        "IndexState",
        "IngestReceipt",
        "IngestionConflictError",
        "IngestionError",
        "IngestionPayloadTooLargeError",
        "IngestionStorageError",
        "IngestionValidationError",
        "InvalidArtifactDigestError",
        "Ledger",
        "LedgerRepository",
        "LedgerSettings",
        "LexicalClause",
        "LifecycleChange",
        "LifecycleDelta",
        "LifecycleResolution",
        "MeasuredCaseResult",
        "MetricDelta",
        "MetricRule",
        "MissingReferenceError",
        "ObservationRecord",
        "ProjectedClaim",
        "ProjectedEdge",
        "ProjectedEntity",
        "ProjectionError",
        "ProjectionLimits",
        "ProjectionOutputError",
        "ProjectionOutputExistsError",
        "ProjectionPolicy",
        "ProjectionPolicyError",
        "ProjectionReceipt",
        "ProjectionValidationError",
        "Query",
        "ReasonPlan",
        "ReasonPolicy",
        "ReasonProjectionError",
        "ReasonProjectionKind",
        "ReasonProjectionOutputError",
        "ReasonProjectionOutputExistsError",
        "ReasonProjectionReceipt",
        "ReasonProjectionValidationError",
        "ReasonRequest",
        "ReasonResult",
        "ReasoningError",
        "ReasoningExecutionConflictError",
        "ReasoningReplayMismatchError",
        "ReasoningResourceLimitError",
        "ReasoningRevisionMismatchError",
        "ReasoningStorageError",
        "ReasoningValidationError",
        "RegressionRule",
        "ReportProvenance",
        "RetrievalError",
        "RetrievalFilters",
        "RetrievalHit",
        "RetrievalRequest",
        "RetrievalResourceLimitError",
        "RetrievalResult",
        "RetrievalRevisionMismatchError",
        "RetrievalStorageError",
        "RetrievalValidationError",
        "RuntimeCaseIdentity",
        "RuntimeCaseProfile",
        "RuntimeEvaluationAdapter",
        "RuntimeEvaluationError",
        "RuntimeEvaluationExecutionError",
        "RuntimeEvaluationIOError",
        "RuntimeEvaluationProfile",
        "RuntimeReasonEvidence",
        "SelectedEvidence",
        "StaleGraphError",
        "StaleIndexError",
        "StoredArtifact",
        "SuiteReport",
        "TraversalRequest",
        "TraversalResult",
        "TraversalValidationError",
        "UnsafeArtifactPathError",
        "UnsupportedSchemaVersionError",
        "UnsupportedStorageEncodingError",
        "__version__",
        "build_evaluation_report",
        "build_graph_snapshot",
        "build_reason_plan",
        "compile_lexical_query",
        "default_projection_policy",
        "default_reason_policy",
        "digest_bytes",
        "evaluate_corpus",
        "evaluate_evaluation_gate",
        "load_evaluation_corpus",
        "load_evaluation_gate_policy",
        "load_evaluation_gate_result",
        "load_evaluation_suite",
        "load_runtime_evaluation_profile",
        "parse_evaluation_gate_policy",
        "parse_evaluation_gate_result",
        "parse_evaluation_report",
        "parse_projection_policy",
        "parse_reason_request",
        "parse_reason_result",
        "parse_retrieval_request",
        "parse_runtime_evaluation_profile",
        "parse_traversal_request",
        "project_status",
        "publish_evaluation_gate_result",
        "publish_reason_projection",
        "render_reason_markdown",
        "render_reason_okf",
        "replay_reason_result",
        "run_evaluation_adapter",
        "run_runtime_evaluation_suite",
        "validate_artifact_digest",
    }
    assert not hasattr(praxisledger, "Retriever")
    assert not hasattr(praxisledger, "Reasoner")
    assert not hasattr(praxisledger, "ingest")

    with praxisledger.Ledger.open(tmp_path / "ledger") as ledger:
        assert ledger.schema_version == 6
        assert ledger.integrity_check() == ("ok",)
        assert ledger.artifact_root.name == "artifacts"
        assert callable(ledger.ingest_artifact)
        assert callable(ledger.ingest_event)
        assert callable(ledger.rebuild_index)
        assert callable(ledger.retrieve)
        assert callable(ledger.project_markdown)
        assert callable(ledger.rebuild_graph)
        assert callable(ledger.traverse_graph)
        assert callable(ledger.reason)
        assert callable(ledger.replay_reasoning)
        assert callable(ledger.project_reasoning)

    with praxisledger.FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        assert _round_trip_artifact(store, b"public artifact") == b"public artifact"

    corpus = praxisledger.load_evaluation_corpus(REPO_ROOT / "fixtures/evaluation/corpus-v1.json")
    assert corpus.corpus_id == "praxisledger-alpha-v1"
    assert len(corpus.cases) == 8


def test_alpha_status_reports_only_completed_end_to_end_capabilities() -> None:
    status = praxisledger.project_status()
    assert status["milestone"] == "alpha"
    assert "sqlite-ledger" in status["implemented"]
    assert "artifact-ingestion" in status["implemented"]
    assert "lexical-retrieval" in status["implemented"]
    assert "markdown-projection" in status["implemented"]
    assert "temporal-graph" in status["implemented"]
    assert "evidence-bound-reasoning" in status["implemented"]
    assert "okf-compatible-projection" in status["implemented"]
    assert "alpha-evaluation-gate" in status["implemented"]
    assert "alpha-evaluation-gate" not in status["planned"]


def test_ledger_close_attempts_both_resources_and_preserves_failures() -> None:
    calls: list[str] = []

    class CloseResource:
        def __init__(self, name: str, error: BaseException | None) -> None:
            self.name = name
            self.error = error

        def close(self) -> None:
            calls.append(self.name)
            if self.error is not None:
                raise self.error

    one_error = RuntimeError("store close failed")
    ledger = praxisledger.Ledger(
        repository=cast(praxisledger.LedgerRepository, CloseResource("repository", None)),
        artifact_store=cast(praxisledger.ArtifactStore, CloseResource("artifact", one_error)),
    )
    with pytest.raises(RuntimeError, match="store close failed") as raised:
        ledger.close()
    assert raised.value is one_error
    assert calls == ["artifact", "repository"]

    calls.clear()
    ledger = praxisledger.Ledger(
        repository=cast(
            praxisledger.LedgerRepository,
            CloseResource("repository", RuntimeError("repository close failed")),
        ),
        artifact_store=cast(
            praxisledger.ArtifactStore,
            CloseResource("artifact", RuntimeError("artifact close failed")),
        ),
    )
    with pytest.raises(BaseExceptionGroup) as grouped:
        ledger.close()
    assert [str(error) for error in grouped.value.exceptions] == [
        "artifact close failed",
        "repository close failed",
    ]
    assert calls == ["artifact", "repository"]
