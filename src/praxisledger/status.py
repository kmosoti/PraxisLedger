"""Truthful project-status reporting for the Bootstrap milestone."""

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
)
_PLANNED: Final[tuple[str, ...]] = (
    "artifact-ingestion",
    "sqlite-ledger",
    "lexical-retrieval",
    "temporal-graph",
    "evidence-bound-reasoning",
    "markdown-okf-projections",
)


def project_status() -> ProjectStatus:
    """Return status without claiming post-Bootstrap capabilities."""

    return {
        "schema_version": "praxisledger.project-status/v1",
        "project": "PraxisLedger",
        "version": VERSION,
        "milestone": "bootstrap",
        "implemented": list(_IMPLEMENTED),
        "planned": list(_PLANNED),
    }
