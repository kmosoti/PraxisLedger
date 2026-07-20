from importlib.metadata import version

import praxisledger
from praxisledger.status import project_status


def test_version_matches_installed_metadata() -> None:
    assert praxisledger.__version__ == version("praxisledger")


def test_project_status_is_truthful_and_returns_fresh_lists() -> None:
    first = project_status()
    second = project_status()

    assert first == {
        "schema_version": "praxisledger.project-status/v1",
        "project": "PraxisLedger",
        "version": "0.1.0.dev0",
        "milestone": "bootstrap",
        "implemented": ["contract-inspection", "versioned-contracts"],
        "planned": [
            "artifact-ingestion",
            "sqlite-ledger",
            "lexical-retrieval",
            "temporal-graph",
            "evidence-bound-reasoning",
            "markdown-okf-projections",
        ],
    }

    first["implemented"].append("sqlite-ledger")
    assert "sqlite-ledger" not in second["implemented"]
