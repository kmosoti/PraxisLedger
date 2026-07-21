"""Bounded deterministic traversal of one verified temporal-graph snapshot."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Final, Literal, cast

from praxisledger.graph_projection import (
    ClaimConflict,
    GraphError,
    GraphResourceLimitError,
    GraphSnapshot,
    ProjectedClaim,
    ProjectedEdge,
    ProjectedEntity,
    effective_status,
    fingerprint_document,
    parse_timestamp,
)
from praxisledger.ingestion import IngestionError, parse_json_document

TRAVERSAL_REQUEST_SCHEMA_VERSION: Final = "praxisledger.traversal_request/v1"
TRAVERSAL_RESULT_SCHEMA_VERSION: Final = "praxisledger.traversal_result/v1"

MAX_TRAVERSAL_START_ENTITIES: Final = 32
MAX_TRAVERSAL_DEPTH: Final = 4
MAX_TRAVERSAL_ENTITIES: Final = 1_000
MAX_TRAVERSAL_EDGES: Final = 5_000
MAX_TRAVERSAL_CLAIMS: Final = 1_000
MAX_TRAVERSAL_RELATION_TYPES: Final = 32

_REQUEST_ID_PATTERN: Final = re.compile(r"trav_[a-z0-9][a-z0-9._-]{0,127}")
_ENTITY_ID_PATTERN: Final = re.compile(r"ent_[a-z0-9][a-z0-9._-]{0,127}")
_TYPE_PATTERN: Final = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*")
_DIGEST_PATTERN: Final = re.compile(r"sha256:[0-9a-f]{64}")

type TraversalDirection = Literal["both", "incoming", "outgoing"]


class TraversalValidationError(GraphError, ValueError):
    """Raised when a graph traversal request violates the public boundary."""

    code: ClassVar[str] = "invalid_request"
    exit_code: ClassVar[int] = 3


@dataclass(frozen=True, slots=True)
class TraversalRequest:
    """Closed bounded request for one exact graph snapshot and historical instant."""

    request_id: str
    graph_fingerprint: str
    start_entity_ids: tuple[str, ...]
    as_of: str
    direction: TraversalDirection
    max_depth: int
    max_entities: int
    max_edges: int
    max_claims: int
    relation_types: tuple[str, ...]
    include_inactive: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": TRAVERSAL_REQUEST_SCHEMA_VERSION,
            "request_id": self.request_id,
            "graph_fingerprint": self.graph_fingerprint,
            "start_entity_ids": list(self.start_entity_ids),
            "as_of": self.as_of,
            "direction": self.direction,
            "max_depth": self.max_depth,
            "max_entities": self.max_entities,
            "max_edges": self.max_edges,
            "max_claims": self.max_claims,
            "relation_types": list(self.relation_types),
            "include_inactive": self.include_inactive,
        }


@dataclass(frozen=True, slots=True)
class TraversedEntity:
    """One resolved entity at its minimum BFS depth."""

    depth: int
    entity: ProjectedEntity

    def as_dict(self) -> dict[str, Any]:
        return {"depth": self.depth, "document": self.entity.as_dict()}


@dataclass(frozen=True, slots=True)
class TraversedEdge:
    """One selected edge with state folded at the request instant."""

    depth: int
    active: bool
    effective_status: str
    edge: ProjectedEdge

    def as_dict(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "active": self.active,
            "effective_status": self.effective_status,
            **self.edge.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class TraversedClaim:
    """One subject-resolved claim with lifecycle and contradiction state."""

    active: bool
    effective_status: str
    contradicted_by_claim_ids: tuple[str, ...]
    claim: ProjectedClaim

    def as_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "effective_status": self.effective_status,
            "contradicted_by_claim_ids": list(self.contradicted_by_claim_ids),
            **self.claim.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class TraversalResult:
    """Deterministic traversal result bound to one graph fingerprint."""

    request_id: str
    ledger_revision: str
    graph_fingerprint: str
    as_of: str
    entities: tuple[TraversedEntity, ...]
    edges: tuple[TraversedEdge, ...]
    claims: tuple[TraversedClaim, ...]
    conflicts: tuple[ClaimConflict, ...]

    @property
    def result_fingerprint(self) -> str:
        return fingerprint_document(self._document(include_fingerprint=False))

    def _document(self, *, include_fingerprint: bool) -> dict[str, Any]:
        result: dict[str, Any] = {
            "schema_version": TRAVERSAL_RESULT_SCHEMA_VERSION,
            "ok": True,
            "request_id": self.request_id,
            "ledger_revision": self.ledger_revision,
            "graph_fingerprint": self.graph_fingerprint,
            "as_of": self.as_of,
            "entities": [entity.as_dict() for entity in self.entities],
            "edges": [edge.as_dict() for edge in self.edges],
            "claims": [claim.as_dict() for claim in self.claims],
            "conflicts": [conflict.as_dict() for conflict in self.conflicts],
        }
        if include_fingerprint:
            result["result_fingerprint"] = self.result_fingerprint
        return result

    def as_dict(self) -> dict[str, Any]:
        return self._document(include_fingerprint=True)


def parse_traversal_request(document: Mapping[str, object]) -> TraversalRequest:
    """Validate and canonicalize one traversal_request v1 document."""

    root = _normalized_document(document)
    required = {
        "schema_version",
        "request_id",
        "graph_fingerprint",
        "start_entity_ids",
        "as_of",
        "direction",
        "max_depth",
        "max_entities",
        "max_edges",
        "max_claims",
        "relation_types",
        "include_inactive",
    }
    missing = required - root.keys()
    unexpected = root.keys() - required
    if missing or unexpected:
        raise TraversalValidationError(
            f"traversal fields are invalid; missing={sorted(missing)!r}, "
            f"unexpected={sorted(unexpected)!r}"
        )
    if root["schema_version"] != TRAVERSAL_REQUEST_SCHEMA_VERSION:
        raise TraversalValidationError(
            f"schema_version must be {TRAVERSAL_REQUEST_SCHEMA_VERSION!r}"
        )
    request_id = _pattern(root["request_id"], _REQUEST_ID_PATTERN, "request_id")
    graph_fingerprint = _pattern(root["graph_fingerprint"], _DIGEST_PATTERN, "graph_fingerprint")
    start_entity_ids = _string_array(
        root["start_entity_ids"],
        "start_entity_ids",
        _ENTITY_ID_PATTERN,
        maximum=MAX_TRAVERSAL_START_ENTITIES,
        required=True,
    )
    as_of, _ = parse_timestamp(root["as_of"], "as_of")
    direction = root["direction"]
    if direction not in {"both", "incoming", "outgoing"}:
        raise TraversalValidationError("direction must be both, incoming, or outgoing")
    max_depth = _integer(root["max_depth"], 0, MAX_TRAVERSAL_DEPTH, "max_depth")
    max_entities = _integer(root["max_entities"], 1, MAX_TRAVERSAL_ENTITIES, "max_entities")
    max_edges = _integer(root["max_edges"], 0, MAX_TRAVERSAL_EDGES, "max_edges")
    max_claims = _integer(root["max_claims"], 0, MAX_TRAVERSAL_CLAIMS, "max_claims")
    if len(start_entity_ids) > max_entities:
        raise TraversalValidationError("max_entities must cover every start entity")
    relation_types = _string_array(
        root["relation_types"],
        "relation_types",
        _TYPE_PATTERN,
        maximum=MAX_TRAVERSAL_RELATION_TYPES,
        required=False,
    )
    include_inactive = root["include_inactive"]
    if type(include_inactive) is not bool:
        raise TraversalValidationError("include_inactive must be a boolean")
    return TraversalRequest(
        request_id=request_id,
        graph_fingerprint=graph_fingerprint,
        start_entity_ids=start_entity_ids,
        as_of=as_of,
        direction=cast(TraversalDirection, direction),
        max_depth=max_depth,
        max_entities=max_entities,
        max_edges=max_edges,
        max_claims=max_claims,
        relation_types=relation_types,
        include_inactive=include_inactive,
    )


def traverse_graph(snapshot: GraphSnapshot, request: TraversalRequest) -> TraversalResult:
    """Run stable bounded BFS using edge state active at the request instant."""

    if not isinstance(snapshot, GraphSnapshot):
        raise TypeError("snapshot must be a GraphSnapshot")
    if not isinstance(request, TraversalRequest):
        raise TypeError("request must be a TraversalRequest")
    request = parse_traversal_request(request.as_dict())
    if request.graph_fingerprint != snapshot.graph_fingerprint:
        raise TraversalValidationError("request graph_fingerprint does not match the snapshot")
    as_of = parse_timestamp(request.as_of, "request.as_of")[1]
    entities_by_id = {entity.entity_id: entity for entity in snapshot.entities}
    missing = set(request.start_entity_ids) - entities_by_id.keys()
    if missing:
        raise TraversalValidationError(f"start entities do not exist: {sorted(missing)!r}")

    edge_state = {
        edge.edge_id: effective_status(
            edge.valid_from, edge.valid_until, "active", edge.lifecycle, as_of
        )
        for edge in snapshot.edges
    }
    eligible_edges = tuple(
        edge
        for edge in snapshot.edges
        if (not request.relation_types or edge.relation_type in request.relation_types)
        and edge_state[edge.edge_id][0]
    )
    depths = dict.fromkeys(request.start_entity_ids, 0)
    selected_edge_depths: dict[str, int] = {}
    frontier = tuple(sorted(request.start_entity_ids))
    for depth in range(request.max_depth):
        next_frontier: set[str] = set()
        for edge in eligible_edges:
            neighbors = _neighbors(edge, frontier, request.direction)
            if not neighbors:
                continue
            selected_edge_depths.setdefault(edge.edge_id, depth + 1)
            if len(selected_edge_depths) > request.max_edges:
                raise GraphResourceLimitError(f"traversal exceeds max_edges={request.max_edges}")
            for neighbor in neighbors:
                if neighbor not in depths:
                    if len(depths) >= request.max_entities:
                        raise GraphResourceLimitError(
                            f"traversal exceeds max_entities={request.max_entities}"
                        )
                    depths[neighbor] = depth + 1
                    next_frontier.add(neighbor)
        frontier = tuple(sorted(next_frontier))
        if not frontier:
            break

    if request.include_inactive:
        for edge in snapshot.edges:
            if edge.edge_id in selected_edge_depths:
                continue
            if edge_state[edge.edge_id][0]:
                continue
            if request.relation_types and edge.relation_type not in request.relation_types:
                continue
            if parse_timestamp(edge.valid_from, "edge.valid_from")[1] > as_of:
                continue
            if edge.source_entity_id in depths and edge.target_entity_id in depths:
                selected_edge_depths[edge.edge_id] = max(
                    depths[edge.source_entity_id], depths[edge.target_entity_id]
                )
                if len(selected_edge_depths) > request.max_edges:
                    raise GraphResourceLimitError(
                        f"traversal exceeds max_edges={request.max_edges}"
                    )

    entities = tuple(
        TraversedEntity(depths[entity_id], entities_by_id[entity_id])
        for entity_id in sorted(depths, key=lambda value: (depths[value], value))
    )
    edges_by_id = {edge.edge_id: edge for edge in snapshot.edges}
    edges = tuple(
        TraversedEdge(
            depth=selected_edge_depths[edge_id],
            active=edge_state[edge_id][0],
            effective_status=edge_state[edge_id][1],
            edge=edges_by_id[edge_id],
        )
        for edge_id in sorted(
            selected_edge_depths,
            key=lambda value: (
                selected_edge_depths[value],
                edges_by_id[value].source_entity_id,
                edges_by_id[value].target_entity_id,
                edges_by_id[value].relation_type,
                value,
            ),
        )
    )

    selected_claims: list[tuple[ProjectedClaim, bool, str]] = []
    for claim in snapshot.claims:
        if claim.subject_entity_id not in depths:
            continue
        active, status = effective_status(
            claim.valid_from, claim.valid_until, claim.status, claim.lifecycle, as_of
        )
        started = parse_timestamp(claim.valid_from, "claim.valid_from")[1] <= as_of
        if active or (request.include_inactive and started):
            selected_claims.append((claim, active, status))
            if len(selected_claims) > request.max_claims:
                raise GraphResourceLimitError(f"traversal exceeds max_claims={request.max_claims}")
    selected_claim_ids = {claim.claim_id for claim, _, _ in selected_claims}
    conflicts = tuple(
        conflict
        for conflict in snapshot.conflicts
        if conflict.left_claim_id in selected_claim_ids
        and conflict.right_claim_id in selected_claim_ids
        and parse_timestamp(conflict.effective_at, "conflict.effective_at")[1] <= as_of
    )
    contradicted_by: dict[str, list[str]] = {}
    for conflict in conflicts:
        contradicted_by.setdefault(conflict.left_claim_id, []).append(conflict.right_claim_id)
        contradicted_by.setdefault(conflict.right_claim_id, []).append(conflict.left_claim_id)
    claims = tuple(
        TraversedClaim(
            active=active,
            effective_status=status,
            contradicted_by_claim_ids=tuple(sorted(set(contradicted_by.get(claim.claim_id, ())))),
            claim=claim,
        )
        for claim, active, status in selected_claims
    )
    return TraversalResult(
        request_id=request.request_id,
        ledger_revision=snapshot.ledger_revision,
        graph_fingerprint=snapshot.graph_fingerprint,
        as_of=request.as_of,
        entities=entities,
        edges=edges,
        claims=claims,
        conflicts=conflicts,
    )


def traversal_failure_document(error: GraphError) -> dict[str, Any]:
    """Return a traversal-result failure branch with bounded text."""

    message = str(error) or error.code
    if len(message) > 4_096:
        message = f"{message[:4_093]}..."
    return {
        "schema_version": TRAVERSAL_RESULT_SCHEMA_VERSION,
        "ok": False,
        "error": {"code": error.code, "message": message},
    }


def _neighbors(
    edge: ProjectedEdge, frontier: tuple[str, ...], direction: TraversalDirection
) -> tuple[str, ...]:
    current = set(frontier)
    result: set[str] = set()
    if direction in {"both", "outgoing"} and edge.source_entity_id in current:
        result.add(edge.target_entity_id)
    if direction in {"both", "incoming"} and edge.target_entity_id in current:
        result.add(edge.source_entity_id)
    return tuple(sorted(result))


def _normalized_document(value: Mapping[str, object]) -> dict[str, Any]:
    try:
        encoded = json.dumps(
            dict(value), allow_nan=False, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        return parse_json_document(encoded, source="traversal request")
    except (IngestionError, RecursionError, TypeError, ValueError, UnicodeEncodeError) as error:
        raise TraversalValidationError(
            "traversal request must be bounded canonical JSON"
        ) from error


def _pattern(value: object, pattern: re.Pattern[str], path: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise TraversalValidationError(f"{path} has an invalid value")
    return value


def _integer(value: object, minimum: int, maximum: int, path: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise TraversalValidationError(f"{path} must be an integer between {minimum} and {maximum}")
    return value


def _string_array(
    value: object,
    path: str,
    pattern: re.Pattern[str],
    *,
    maximum: int,
    required: bool,
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise TraversalValidationError(f"{path} must be an array")
    if len(value) > maximum or (required and not value):
        qualifier = f"between 1 and {maximum}" if required else f"at most {maximum}"
        raise TraversalValidationError(f"{path} must contain {qualifier} values")
    result = tuple(_pattern(item, pattern, f"{path}[{index}]") for index, item in enumerate(value))
    if len(result) != len(set(result)):
        raise TraversalValidationError(f"{path} must contain unique values")
    return tuple(sorted(result))
