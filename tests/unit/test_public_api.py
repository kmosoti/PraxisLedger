from pathlib import Path

import praxisledger


def test_embedded_sdk_exports_only_implemented_boundaries(tmp_path: Path) -> None:
    assert set(praxisledger.__all__) == {
        "Ledger",
        "LedgerRepository",
        "LedgerSettings",
        "__version__",
        "project_status",
    }
    assert not hasattr(praxisledger, "ArtifactStore")
    assert not hasattr(praxisledger, "EvaluationCorpus")
    assert not hasattr(praxisledger, "Retriever")
    assert not hasattr(praxisledger, "Reasoner")
    assert not hasattr(praxisledger, "ingest")

    with praxisledger.Ledger.open(tmp_path / "ledger") as ledger:
        assert ledger.schema_version == 2
        assert ledger.integrity_check() == ("ok",)


def test_bootstrap_status_remains_truthful_after_storage_foundation() -> None:
    status = praxisledger.project_status()
    assert status["milestone"] == "bootstrap"
    assert "sqlite-ledger" in status["planned"]
    assert "sqlite-ledger" not in status["implemented"]
    assert "artifact-ingestion" in status["planned"]
    assert "lexical-retrieval" in status["planned"]
    assert "temporal-graph" in status["planned"]
