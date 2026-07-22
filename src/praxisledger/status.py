"""Truthful project-status reporting after the PL-07b Alpha exit gate."""

from typing import Final, TypedDict

from praxisledger._version import VERSION


class ProjectStatus(TypedDict):
    """Stable JSON shape returned by the bootstrap status surface."""

    schema_version: str
    project: str
    version: str
    milestone: str
    implemented: list[str]
    planned: list[str]


_IMPLEMENTED: Final[tuple[str, ...]] = (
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
)
_PLANNED: Final[tuple[str, ...]] = (
    "vector-fallback",
    "daemon-transports",
    "integrations",
)


def project_status() -> ProjectStatus:
    """Return status after the authenticated Alpha evaluation gate passed."""

    return {
        "schema_version": "praxisledger.project-status/v1",
        "project": "PraxisLedger",
        "version": VERSION,
        "milestone": "alpha",
        "implemented": list(_IMPLEMENTED),
        "planned": list(_PLANNED),
    }
