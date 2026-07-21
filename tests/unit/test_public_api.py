from pathlib import Path

import praxisledger

REPO_ROOT = Path(__file__).parents[2]


def _round_trip_artifact(store: praxisledger.ArtifactStore, data: bytes) -> bytes:
    return store.read(store.put(data).digest)


def test_embedded_sdk_exports_only_implemented_boundaries(tmp_path: Path) -> None:
    assert set(praxisledger.__all__) == {
        "ArtifactAudit",
        "ArtifactAuditFinding",
        "ArtifactAuditLimitError",
        "ArtifactCorruptionError",
        "ArtifactNotFoundError",
        "ArtifactStore",
        "ArtifactStoreError",
        "ArtifactTooLargeError",
        "CalibrationUnavailableError",
        "CaseAssessment",
        "CaseResult",
        "ClaimAssessment",
        "CorpusValidationError",
        "EvaluationAdapter",
        "EvaluationCase",
        "EvaluationCaseOutcome",
        "EvaluationCorpus",
        "EvaluationInputError",
        "EvaluationMetrics",
        "EvaluationReport",
        "EvaluationRun",
        "EvaluationTask",
        "FilesystemArtifactStore",
        "InvalidArtifactDigestError",
        "Ledger",
        "LedgerRepository",
        "LedgerSettings",
        "MeasuredCaseResult",
        "ReportProvenance",
        "StoredArtifact",
        "UnsafeArtifactPathError",
        "__version__",
        "build_evaluation_report",
        "digest_bytes",
        "evaluate_corpus",
        "load_evaluation_corpus",
        "parse_evaluation_report",
        "project_status",
        "run_evaluation_adapter",
        "validate_artifact_digest",
    }
    assert not hasattr(praxisledger, "Retriever")
    assert not hasattr(praxisledger, "Reasoner")
    assert not hasattr(praxisledger, "ingest")

    with praxisledger.Ledger.open(tmp_path / "ledger") as ledger:
        assert ledger.schema_version == 2
        assert ledger.integrity_check() == ("ok",)

    with praxisledger.FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        assert _round_trip_artifact(store, b"public artifact") == b"public artifact"

    corpus = praxisledger.load_evaluation_corpus(REPO_ROOT / "fixtures/evaluation/corpus-v1.json")
    assert corpus.corpus_id == "praxisledger-alpha-v1"
    assert len(corpus.cases) == 8


def test_bootstrap_status_remains_truthful_after_storage_foundation() -> None:
    status = praxisledger.project_status()
    assert status["milestone"] == "bootstrap"
    assert "sqlite-ledger" in status["planned"]
    assert "sqlite-ledger" not in status["implemented"]
    assert "artifact-ingestion" in status["planned"]
    assert "lexical-retrieval" in status["planned"]
    assert "temporal-graph" in status["planned"]
