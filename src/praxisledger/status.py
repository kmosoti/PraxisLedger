"""Truthful project-status reporting after the PL-06 Alpha reasoning slice."""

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
)
_PLANNED: Final[tuple[str, ...]] = (
    "alpha-evaluation-gate",
    "vector-fallback",
    "daemon-transports",
    "integrations",
)


def project_status() -> ProjectStatus:
    """Return status without claiming the incomplete Alpha evaluation gate."""

    return {
        "schema_version": "praxisledger.project-status/v1",
        "project": "PraxisLedger",
        "version": VERSION,
        "milestone": "mvp",
        "implemented": list(_IMPLEMENTED),
        "planned": list(_PLANNED),
    }
