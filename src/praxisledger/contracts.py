"""Discovery and inspection of PraxisLedger's bundled JSON Schemas."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Final, cast

SCHEMA_DRAFT: Final = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_NAMES: Final[tuple[str, ...]] = (
    "answer",
    "artifact",
    "claim",
    "entity",
    "evaluation_gate_policy",
    "evaluation_gate_policy_v2",
    "evaluation_gate_result",
    "evaluation_report",
    "evaluation_report_v2",
    "evaluation_runtime_profile",
    "evaluation_suite",
    "evidence_event",
    "graph_edge",
    "graph_projection_result",
    "index_result",
    "ingest_result",
    "projection_policy",
    "projection_result",
    "query",
    "reason_policy",
    "reason_policy_v2",
    "reason_projection_result",
    "reason_request",
    "reason_result",
    "reason_result_v2",
    "retrieval_request",
    "retrieval_result",
    "traversal_request",
    "traversal_result",
)


@dataclass(frozen=True, slots=True)
class SchemaSummary:
    """Stable metadata for one public contract."""

    name: str
    schema_id: str
    title: str
    draft: str

    def as_dict(self) -> dict[str, str]:
        """Return the JSON-facing representation."""

        return {
            "draft": self.draft,
            "id": self.schema_id,
            "name": self.name,
            "title": self.title,
        }


def _schema_text(name: str) -> str:
    filename = f"{name}.schema.json"
    packaged = resources.files("praxisledger").joinpath("schemas", filename)
    if packaged.is_file():
        return packaged.read_text(encoding="utf-8")

    source_file = Path(__file__).parents[2] / "schemas" / filename
    if source_file.is_file():
        return source_file.read_text(encoding="utf-8")

    raise FileNotFoundError(f"bundled schema is missing: {filename}")


def load_schema(name: str) -> dict[str, Any]:
    """Load a named schema from the package or editable source tree."""

    if name not in SCHEMA_NAMES:
        expected = ", ".join(SCHEMA_NAMES)
        raise ValueError(f"unknown schema {name!r}; expected one of: {expected}")
    document: object = json.loads(_schema_text(name))
    if not isinstance(document, dict):
        raise ValueError(f"schema {name!r} must be a JSON object")
    return cast(dict[str, Any], document)


def schema_summaries() -> tuple[SchemaSummary, ...]:
    """Return deterministic metadata for all public schemas."""

    summaries: list[SchemaSummary] = []
    for name in SCHEMA_NAMES:
        document = load_schema(name)
        summaries.append(
            SchemaSummary(
                name=name,
                schema_id=str(document["$id"]),
                title=str(document["title"]),
                draft=str(document["$schema"]),
            )
        )
    return tuple(summaries)
