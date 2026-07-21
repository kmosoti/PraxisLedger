from pathlib import Path

import praxisledger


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
        "FilesystemArtifactStore",
        "InvalidArtifactDigestError",
        "Ledger",
        "LedgerRepository",
        "LedgerSettings",
        "StoredArtifact",
        "UnsafeArtifactPathError",
        "__version__",
        "digest_bytes",
        "project_status",
        "validate_artifact_digest",
    }
    assert not hasattr(praxisledger, "EvaluationCorpus")
    assert not hasattr(praxisledger, "Retriever")
    assert not hasattr(praxisledger, "Reasoner")
    assert not hasattr(praxisledger, "ingest")

    with praxisledger.Ledger.open(tmp_path / "ledger") as ledger:
        assert ledger.schema_version == 2
        assert ledger.integrity_check() == ("ok",)

    with praxisledger.FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        assert _round_trip_artifact(store, b"public artifact") == b"public artifact"


def test_bootstrap_status_remains_truthful_after_storage_foundation() -> None:
    status = praxisledger.project_status()
    assert status["milestone"] == "bootstrap"
    assert "sqlite-ledger" in status["planned"]
    assert "sqlite-ledger" not in status["implemented"]
    assert "artifact-ingestion" in status["planned"]
    assert "lexical-retrieval" in status["planned"]
    assert "temporal-graph" in status["planned"]
