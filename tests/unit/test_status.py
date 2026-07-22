from importlib.metadata import version

import praxisledger
from praxisledger.status import project_status


def test_version_matches_installed_metadata() -> None:
    assert praxisledger.__version__ == version("praxisledger")


def test_project_status_reports_alpha_and_returns_fresh_lists() -> None:
    first = project_status()
    second = project_status()

    assert first == {
        "schema_version": "praxisledger.project-status/v1",
        "project": "PraxisLedger",
        "version": "0.1.0.dev0",
        "milestone": "alpha",
        "implemented": [
            "contract-inspection",
            "versioned-contracts",
            "sqlite-ledger",
            "content-addressed-artifacts",
            "artifact-ingestion",
            "evidence-event-ingestion",
            "exact-retrieval",
            "lexical-retrieval",
            "markdown-projection",
            "temporal-graph",
            "evidence-bound-reasoning",
            "okf-compatible-projection",
            "alpha-evaluation-gate",
        ],
        "planned": [
            "vector-fallback",
            "daemon-transports",
            "integrations",
        ],
    }

    first["implemented"].append("answer-generation")
    assert "answer-generation" not in second["implemented"]
