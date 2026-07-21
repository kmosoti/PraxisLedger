"""Explicit, deterministic temporal-graph projection from canonical observations."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar, Final, Literal, cast

from praxisledger.ingestion import IngestionError, parse_json_document
from praxisledger.retrieval import EvidenceSnapshot, canonical_json

PROJECTION_POLICY_SCHEMA_VERSION: Final = "praxisledger.projection_policy/v1"
GRAPH_PROJECTION_RESULT_SCHEMA_VERSION: Final = "praxisledger.graph_projection_result/v1"
GRAPH_SNAPSHOT_SCHEMA_VERSION: Final = "praxisledger.graph_snapshot/v1"

GRAPH_EXIT_VALIDATION: Final = 3
GRAPH_EXIT_STALE: Final = 4
GRAPH_EXIT_STORAGE: Final = 5

MAX_GRAPH_OPERATIONS: Final = 10_000
MAX_PROJECTED_ENTITIES: Final = 5_000
MAX_PROJECTED_EDGES: Final = 5_000
MAX_PROJECTED_CLAIMS: Final = 5_000
MAX_PROJECTED_CONFLICTS: Final = 5_000
MAX_PROJECTED_RECORDS: Final = 10_000
MAX_GRAPH_SNAPSHOT_BYTES: Final = 16 * 1024 * 1024
MAX_GRAPH_EVIDENCE_REFS: Final = 256

_OPERATIONS: Final[tuple[str, ...]] = (
    "claim_contradicted",
    "claim_asserted",
    "claim_retracted",
    "claim_superseded",
    "edge_asserted",
    "edge_retracted",
    "edge_superseded",
    "entity_asserted",
)
_DEFAULT_KINDS: Final[dict[str, str]] = {
    "claim_asserted": "claim.asserted",
    "claim_contradicted": "claim.contradicted",
    "claim_retracted": "claim.retracted",
    "claim_superseded": "claim.superseded",
    "edge_asserted": "edge.asserted",
    "edge_retracted": "edge.retracted",
    "edge_superseded": "edge.superseded",
    "entity_asserted": "entity.asserted",
}
_ID_PATTERNS: Final[dict[str, re.Pattern[str]]] = {
    "claim": re.compile(r"claim_[a-z0-9][a-z0-9._-]{0,127}"),
    "edge": re.compile(r"edge_[a-z0-9][a-z0-9._-]{0,127}"),
    "entity": re.compile(r"ent_[a-z0-9][a-z0-9._-]{0,127}"),
    "event": re.compile(r"evt_[a-z0-9][a-z0-9._-]{0,127}"),
    "observation": re.compile(r"obs_[a-z0-9][a-z0-9._-]{0,127}"),
    "policy": re.compile(r"policy_[a-z0-9][a-z0-9._-]{0,127}"),
}
_TYPE_PATTERN: Final = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*")
_RFC3339_PATTERN: Final = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})"
)
_DIGEST_PATTERN: Final = re.compile(r"sha256:[0-9a-f]{64}")

type EffectiveStatus = Literal["accepted", "active", "candidate", "retracted", "superseded"]


class GraphError(RuntimeError):
    """Base class for stable graph projection and traversal failures."""

    code: ClassVar[str] = "graph_failure"
    exit_code: ClassVar[int] = GRAPH_EXIT_STORAGE


class GraphValidationError(GraphError, ValueError):
    """Raised when explicit graph evidence violates the projection contract."""

    code = "invalid_projection"
    exit_code = GRAPH_EXIT_VALIDATION


class ProjectionPolicyError(GraphValidationError):
    """Raised when a projection policy is malformed or unsupported."""

    code = "invalid_policy"


class GraphResourceLimitError(GraphValidationError):
    """Raised before graph projection or traversal exceeds a declared bound."""

    code = "resource_limit"


class GraphRevisionMismatchError(GraphError):
    """Raised when a rebuild no longer names the canonical ledger revision."""

    code = "revision_mismatch"
    exit_code = GRAPH_EXIT_STALE


class StaleGraphError(GraphError):
    """Raised when traversal does not name the current fresh graph snapshot."""

    code = "stale_graph"
    exit_code = GRAPH_EXIT_STALE


class GraphStorageError(GraphError):
    """Raised when persisted derived graph state is invalid or unavailable."""

    code = "storage_failure"


@dataclass(frozen=True, order=True, slots=True)
class EvidenceReference:
    """Exact immutable evidence identity for one projected fact or operation."""

    event_id: str
    observation_id: str

    def as_dict(self) -> dict[str, str]:
        return {"event_id": self.event_id, "observation_id": self.observation_id}


@dataclass(frozen=True, slots=True)
class ProjectionLimits:
    """Caller-selected limits constrained by implementation hard ceilings."""

    max_operations: int
    max_entities: int
    max_edges: int
    max_claims: int
    max_conflicts: int

    def as_dict(self) -> dict[str, int]:
        return {
            "max_claims": self.max_claims,
            "max_conflicts": self.max_conflicts,
            "max_edges": self.max_edges,
            "max_entities": self.max_entities,
            "max_operations": self.max_operations,
        }


@dataclass(frozen=True, slots=True)
class ProjectionPolicy:
    """Closed mapping from reserved observation kinds to graph operations."""

    policy_id: str
    operation_kinds: tuple[tuple[str, str], ...]
    limits: ProjectionLimits

    @property
    def policy_fingerprint(self) -> str:
        return _fingerprint(self.as_dict())

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PROJECTION_POLICY_SCHEMA_VERSION,
            "policy_id": self.policy_id,
            "operations": dict(self.operation_kinds),
            "limits": self.limits.as_dict(),
        }

    def operation_for(self, kind: str) -> str | None:
        for operation, reserved_kind in self.operation_kinds:
            if reserved_kind == kind:
                return operation
        return None


@dataclass(frozen=True, slots=True)
class ProjectedEntity:
    """Validated entity document carried by one explicit assertion observation."""

    entity_id: str
    entity_type: str
    name: str
    aliases: tuple[str, ...]
    first_observed_at: str
    evidence_refs: tuple[EvidenceReference, ...]
    attributes_json: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "praxisledger.entity/v1",
            "entity_id": self.entity_id,
            "entity_type": self.entity_type,
            "name": self.name,
            "aliases": list(self.aliases),
            "first_observed_at": self.first_observed_at,
            "evidence_refs": [reference.as_dict() for reference in self.evidence_refs],
            "attributes": _json_object(self.attributes_json, "stored entity attributes"),
        }


@dataclass(frozen=True, order=True, slots=True)
class LifecycleChange:
    """Evidence-linked effective lifecycle transition."""

    effective_at: str
    status: Literal["retracted", "superseded"]
    replacement_id: str | None
    evidence_refs: tuple[EvidenceReference, ...]

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "effective_at": self.effective_at,
            "status": self.status,
            "evidence_refs": [reference.as_dict() for reference in self.evidence_refs],
        }
        if self.replacement_id is not None:
            result["replacement_id"] = self.replacement_id
        return result


def _lifecycle_sort_key(
    change: LifecycleChange,
) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    return (
        change.effective_at,
        change.status,
        change.replacement_id or "",
        tuple((reference.event_id, reference.observation_id) for reference in change.evidence_refs),
    )


@dataclass(frozen=True, slots=True)
class _PendingLifecycle:
    subject_kind: Literal["claim", "edge"]
    target_id: str
    status: Literal["retracted", "superseded"]
    replacement_id: str | None
    effective_at: str
    evidence_refs: tuple[EvidenceReference, ...]


@dataclass(frozen=True, slots=True)
class ProjectedEdge:
    """Validated temporal edge and its immutable lifecycle evidence."""

    edge_id: str
    source_entity_id: str
    target_entity_id: str
    relation_type: str
    valid_from: str
    valid_until: str | None
    confidence: float
    evidence_refs: tuple[EvidenceReference, ...]
    supersedes_edge_ids: tuple[str, ...]
    lifecycle: tuple[LifecycleChange, ...] = ()

    def document(self) -> dict[str, Any]:
        return {
            "schema_version": "praxisledger.graph_edge/v1",
            "edge_id": self.edge_id,
            "source_entity_id": self.source_entity_id,
            "target_entity_id": self.target_entity_id,
            "relation_type": self.relation_type,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "confidence": self.confidence,
            "status": "active",
            "evidence_refs": [reference.as_dict() for reference in self.evidence_refs],
            "supersedes_edge_ids": list(self.supersedes_edge_ids),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "document": self.document(),
            "lifecycle": [change.as_dict() for change in self.lifecycle],
        }


@dataclass(frozen=True, slots=True)
class ProjectedClaim:
    """Validated temporal claim and its immutable lifecycle evidence."""

    claim_id: str
    subject_entity_id: str
    predicate: str
    object_json: str
    valid_from: str
    valid_until: str | None
    confidence: float
    status: Literal["accepted", "candidate"]
    derived_at: str
    evidence_refs: tuple[EvidenceReference, ...]
    supersedes_claim_ids: tuple[str, ...]
    lifecycle: tuple[LifecycleChange, ...] = ()

    def object_value(self) -> dict[str, Any]:
        return _json_object(self.object_json, "stored claim object")

    def document(self) -> dict[str, Any]:
        return {
            "schema_version": "praxisledger.claim/v1",
            "claim_id": self.claim_id,
            "subject_entity_id": self.subject_entity_id,
            "predicate": self.predicate,
            "object": self.object_value(),
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "confidence": self.confidence,
            "status": self.status,
            "derived_at": self.derived_at,
            "evidence_refs": [reference.as_dict() for reference in self.evidence_refs],
            "supersedes_claim_ids": list(self.supersedes_claim_ids),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "document": self.document(),
            "lifecycle": [change.as_dict() for change in self.lifecycle],
        }


@dataclass(frozen=True, order=True, slots=True)
class ClaimConflict:
    """Explicit contradiction between two retained claims."""

    left_claim_id: str
    right_claim_id: str
    effective_at: str
    evidence_refs: tuple[EvidenceReference, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "left_claim_id": self.left_claim_id,
            "right_claim_id": self.right_claim_id,
            "effective_at": self.effective_at,
            "evidence_refs": [reference.as_dict() for reference in self.evidence_refs],
        }


@dataclass(frozen=True, slots=True)
class GraphSnapshot:
    """Complete deterministic graph projection for one evidence revision and policy."""

    ledger_revision: str
    policy: ProjectionPolicy
    entities: tuple[ProjectedEntity, ...]
    edges: tuple[ProjectedEdge, ...]
    claims: tuple[ProjectedClaim, ...]
    conflicts: tuple[ClaimConflict, ...]

    @property
    def graph_fingerprint(self) -> str:
        return _fingerprint(self.fingerprint_document())

    def fingerprint_document(self) -> dict[str, Any]:
        return {
            "schema_version": GRAPH_SNAPSHOT_SCHEMA_VERSION,
            "ledger_revision": self.ledger_revision,
            "policy": self.policy.as_dict(),
            "entities": [entity.as_dict() for entity in self.entities],
            "edges": [edge.as_dict() for edge in self.edges],
            "claims": [claim.as_dict() for claim in self.claims],
            "conflicts": [conflict.as_dict() for conflict in self.conflicts],
        }


@dataclass(frozen=True, slots=True)
class GraphProjectionState:
    """Current derived graph identity without an implicit freshness claim."""

    ledger_revision: str
    policy_id: str
    policy_fingerprint: str
    graph_fingerprint: str


@dataclass(frozen=True, slots=True)
class GraphProjectionReceipt:
    """Public receipt for one atomic graph rebuild."""

    ledger_revision: str
    policy_id: str
    policy_fingerprint: str
    graph_fingerprint: str
    entity_count: int
    edge_count: int
    claim_count: int
    conflict_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": GRAPH_PROJECTION_RESULT_SCHEMA_VERSION,
            "ok": True,
            "operation": "rebuild",
            "ledger_revision": self.ledger_revision,
            "policy_id": self.policy_id,
            "policy_fingerprint": self.policy_fingerprint,
            "graph_fingerprint": self.graph_fingerprint,
            "entity_count": self.entity_count,
            "edge_count": self.edge_count,
            "claim_count": self.claim_count,
            "conflict_count": self.conflict_count,
        }


def default_projection_policy() -> ProjectionPolicy:
    """Return the fixed v1 policy under the implementation hard ceilings."""

    return ProjectionPolicy(
        policy_id="policy_temporal_graph_v1",
        operation_kinds=tuple(sorted(_DEFAULT_KINDS.items())),
        limits=ProjectionLimits(
            max_operations=MAX_GRAPH_OPERATIONS,
            max_entities=MAX_PROJECTED_ENTITIES,
            max_edges=MAX_PROJECTED_EDGES,
            max_claims=MAX_PROJECTED_CLAIMS,
            max_conflicts=MAX_PROJECTED_CONFLICTS,
        ),
    )


def parse_projection_policy(document: Mapping[str, object]) -> ProjectionPolicy:
    """Validate one closed additive projection-policy v1 document."""

    root = _normalized_document(document, "projection policy", ProjectionPolicyError)
    _keys(
        root,
        {"schema_version", "policy_id", "operations", "limits"},
        set(),
        "policy",
        ProjectionPolicyError,
    )
    if root["schema_version"] != PROJECTION_POLICY_SCHEMA_VERSION:
        raise ProjectionPolicyError(
            f"policy.schema_version must be {PROJECTION_POLICY_SCHEMA_VERSION!r}"
        )
    policy_id = _identifier(root["policy_id"], "policy", "policy.policy_id", ProjectionPolicyError)
    operations = _object(root["operations"], "policy.operations", ProjectionPolicyError)
    _keys(operations, set(_OPERATIONS), set(), "policy.operations", ProjectionPolicyError)
    operation_kinds = tuple(
        sorted(
            (
                operation,
                _type_name(
                    operations[operation], f"policy.operations.{operation}", ProjectionPolicyError
                ),
            )
            for operation in _OPERATIONS
        )
    )
    kinds = [kind for _, kind in operation_kinds]
    if len(kinds) != len(set(kinds)):
        raise ProjectionPolicyError("policy.operations values must be unique reserved kinds")
    limits = _object(root["limits"], "policy.limits", ProjectionPolicyError)
    limit_names = {
        "max_claims": MAX_PROJECTED_CLAIMS,
        "max_conflicts": MAX_PROJECTED_CONFLICTS,
        "max_edges": MAX_PROJECTED_EDGES,
        "max_entities": MAX_PROJECTED_ENTITIES,
        "max_operations": MAX_GRAPH_OPERATIONS,
    }
    _keys(limits, set(limit_names), set(), "policy.limits", ProjectionPolicyError)
    parsed_limits = {
        name: _bounded_integer(
            limits[name], 1, maximum, f"policy.limits.{name}", ProjectionPolicyError
        )
        for name, maximum in limit_names.items()
    }
    return ProjectionPolicy(
        policy_id=policy_id,
        operation_kinds=operation_kinds,
        limits=ProjectionLimits(**parsed_limits),
    )


def build_graph_snapshot(snapshot: EvidenceSnapshot, policy: ProjectionPolicy) -> GraphSnapshot:
    """Project explicit reserved observations and validate the complete graph."""

    if not isinstance(snapshot, EvidenceSnapshot):
        raise TypeError("snapshot must be an EvidenceSnapshot")
    if not isinstance(policy, ProjectionPolicy):
        raise TypeError("policy must be a ProjectionPolicy")
    policy = parse_projection_policy(policy.as_dict())
    if _DIGEST_PATTERN.fullmatch(snapshot.ledger_revision) is None:
        raise GraphValidationError("snapshot ledger revision is invalid")

    observation_refs = {
        EvidenceReference(event.event_id, observation.observation_id)
        for event in snapshot.events
        for observation in event.observations
    }
    entities: dict[str, ProjectedEntity] = {}
    edges: dict[str, ProjectedEdge] = {}
    claims: dict[str, ProjectedClaim] = {}
    raw_lifecycle: list[_PendingLifecycle] = []
    raw_conflicts: list[ClaimConflict] = []
    operation_count = 0

    for event in snapshot.events:
        for observation in event.observations:
            operation = policy.operation_for(observation.kind)
            if operation is None:
                continue
            operation_count += 1
            if operation_count > policy.limits.max_operations:
                raise GraphResourceLimitError(
                    f"graph projection has more than {policy.limits.max_operations} operations"
                )
            reference = EvidenceReference(event.event_id, observation.observation_id)
            attributes = _json_object(observation.attributes_json, f"attributes for {reference}")
            if operation == "entity_asserted":
                document = _operation_document(attributes, reference)
                entity = _parse_entity(document, reference, observation_refs)
                _insert_unique(entities, entity.entity_id, entity, "entity")
            elif operation == "edge_asserted":
                document = _operation_document(attributes, reference)
                edge = _parse_edge(document, reference, observation_refs)
                _insert_unique(edges, edge.edge_id, edge, "edge")
            elif operation == "claim_asserted":
                document = _operation_document(attributes, reference)
                claim = _parse_claim(document, reference, observation_refs)
                _insert_unique(claims, claim.claim_id, claim, "claim")
            elif operation in {"edge_retracted", "claim_retracted"}:
                _keys(attributes, {"target_id", "effective_at"}, set(), str(reference))
                subject_kind = operation.removesuffix("_retracted")
                target_id = _identifier(
                    attributes["target_id"], subject_kind, f"{reference}.target_id"
                )
                effective_at, _ = _timestamp(
                    attributes["effective_at"], f"{reference}.effective_at"
                )
                raw_lifecycle.append(
                    _PendingLifecycle(
                        cast(Literal["claim", "edge"], subject_kind),
                        target_id,
                        "retracted",
                        None,
                        effective_at,
                        (reference,),
                    )
                )
            elif operation in {"edge_superseded", "claim_superseded"}:
                _keys(
                    attributes,
                    {"target_id", "replacement_id", "effective_at"},
                    set(),
                    str(reference),
                )
                subject_kind = operation.removesuffix("_superseded")
                target_id = _identifier(
                    attributes["target_id"], subject_kind, f"{reference}.target_id"
                )
                replacement_id = _identifier(
                    attributes["replacement_id"],
                    subject_kind,
                    f"{reference}.replacement_id",
                )
                effective_at, _ = _timestamp(
                    attributes["effective_at"], f"{reference}.effective_at"
                )
                raw_lifecycle.append(
                    _PendingLifecycle(
                        cast(Literal["claim", "edge"], subject_kind),
                        target_id,
                        "superseded",
                        replacement_id,
                        effective_at,
                        (reference,),
                    )
                )
            else:
                _keys(
                    attributes,
                    {"left_claim_id", "right_claim_id", "effective_at"},
                    set(),
                    str(reference),
                )
                left = _identifier(
                    attributes["left_claim_id"], "claim", f"{reference}.left_claim_id"
                )
                right = _identifier(
                    attributes["right_claim_id"], "claim", f"{reference}.right_claim_id"
                )
                if left == right:
                    raise GraphValidationError(f"{reference} cannot contradict a claim with itself")
                effective_at, _ = _timestamp(
                    attributes["effective_at"], f"{reference}.effective_at"
                )
                left, right = sorted((left, right))
                raw_conflicts.append(ClaimConflict(left, right, effective_at, (reference,)))

    _limit(len(entities), policy.limits.max_entities, "entities")
    _limit(len(edges), policy.limits.max_edges, "edges")
    _limit(len(claims), policy.limits.max_claims, "claims")
    _limit(len(raw_conflicts), policy.limits.max_conflicts, "conflicts")
    _limit(
        len(entities) + len(edges) + len(claims) + len(raw_conflicts),
        MAX_PROJECTED_RECORDS,
        "records",
    )

    _validate_graph_references(entities, edges, claims)
    edge_changes, claim_changes = _resolve_lifecycle(edges, claims, raw_lifecycle)
    conflicts = _validate_conflicts(claims, raw_conflicts)
    _validate_lifecycle(edges, edge_changes, "edge", stored=False)
    _validate_lifecycle(claims, claim_changes, "claim", stored=False)
    _validate_supersession_graph(edges, edge_changes, "edge")
    _validate_supersession_graph(claims, claim_changes, "claim")

    final_edges = tuple(
        _edge_with_lifecycle(
            edges[edge_id],
            tuple(sorted(edge_changes.get(edge_id, ()), key=_lifecycle_sort_key)),
        )
        for edge_id in sorted(edges)
    )
    final_claims = tuple(
        _claim_with_lifecycle(
            claims[claim_id],
            tuple(sorted(claim_changes.get(claim_id, ()), key=_lifecycle_sort_key)),
        )
        for claim_id in sorted(claims)
    )
    result = GraphSnapshot(
        ledger_revision=snapshot.ledger_revision,
        policy=policy,
        entities=tuple(entities[entity_id] for entity_id in sorted(entities)),
        edges=final_edges,
        claims=final_claims,
        conflicts=conflicts,
    )
    encoded = canonical_json(result.fingerprint_document()).encode("utf-8")
    if len(encoded) > MAX_GRAPH_SNAPSHOT_BYTES:
        raise GraphResourceLimitError(
            f"graph snapshot exceeds {MAX_GRAPH_SNAPSHOT_BYTES} serialized bytes"
        )
    return result


def restore_graph_snapshot(
    *,
    ledger_revision: str,
    policy_document: Mapping[str, object],
    entity_documents: Sequence[Mapping[str, object]],
    edge_documents: Sequence[Mapping[str, object]],
    claim_documents: Sequence[Mapping[str, object]],
    conflict_documents: Sequence[Mapping[str, object]],
) -> GraphSnapshot:
    """Rebuild a typed snapshot from bounded persisted projection rows."""

    if _DIGEST_PATTERN.fullmatch(ledger_revision) is None:
        raise GraphStorageError("stored graph ledger revision is invalid")
    try:
        policy = parse_projection_policy(policy_document)
        entities = tuple(
            sorted(
                (_parse_entity(document, None, None) for document in entity_documents),
                key=lambda value: value.entity_id,
            )
        )
        edges = tuple(
            sorted(
                (_parse_stored_edge(document) for document in edge_documents),
                key=lambda value: value.edge_id,
            )
        )
        claims = tuple(
            sorted(
                (_parse_stored_claim(document) for document in claim_documents),
                key=lambda value: value.claim_id,
            )
        )
        conflicts = tuple(sorted(_parse_stored_conflict(item) for item in conflict_documents))
        _limit(len(entities), policy.limits.max_entities, "entities")
        _limit(len(edges), policy.limits.max_edges, "edges")
        _limit(len(claims), policy.limits.max_claims, "claims")
        _limit(len(conflicts), policy.limits.max_conflicts, "conflicts")
        _limit(
            len(entities) + len(edges) + len(claims) + len(conflicts),
            MAX_PROJECTED_RECORDS,
            "records",
        )
        _require_unique_ids((entity.entity_id for entity in entities), "stored entities")
        _require_unique_ids((edge.edge_id for edge in edges), "stored edges")
        _require_unique_ids((claim.claim_id for claim in claims), "stored claims")
        entity_map = {item.entity_id: item for item in entities}
        edge_map = {item.edge_id: item for item in edges}
        claim_map = {item.claim_id: item for item in claims}
        _validate_graph_references(entity_map, edge_map, claim_map)
        edge_changes = {edge.edge_id: edge.lifecycle for edge in edges if edge.lifecycle}
        claim_changes = {claim.claim_id: claim.lifecycle for claim in claims if claim.lifecycle}
        _validate_lifecycle(edge_map, edge_changes, "edge", stored=True)
        _validate_lifecycle(claim_map, claim_changes, "claim", stored=True)
        _validate_supersession_graph(edge_map, edge_changes, "edge")
        _validate_supersession_graph(claim_map, claim_changes, "claim")
        conflicts = _validate_conflicts(claim_map, conflicts)
    except GraphError as error:
        raise GraphStorageError("stored graph snapshot is invalid") from error
    result = GraphSnapshot(ledger_revision, policy, entities, edges, claims, conflicts)
    if (
        len(canonical_json(result.fingerprint_document()).encode("utf-8"))
        > MAX_GRAPH_SNAPSHOT_BYTES
    ):
        raise GraphResourceLimitError(
            f"stored graph snapshot exceeds {MAX_GRAPH_SNAPSHOT_BYTES} serialized bytes"
        )
    return result


def graph_projection_failure_document(error: GraphError) -> dict[str, Any]:
    """Return the graph-rebuild failure branch with a bounded stable message."""

    return {
        "schema_version": GRAPH_PROJECTION_RESULT_SCHEMA_VERSION,
        "ok": False,
        "operation": "rebuild",
        "error": {"code": error.code, "message": _bounded_message(error)},
    }


def effective_status(
    valid_from: str,
    valid_until: str | None,
    base_status: Literal["active", "accepted", "candidate"],
    lifecycle: Sequence[LifecycleChange],
    as_of: datetime,
) -> tuple[bool, EffectiveStatus]:
    """Fold inclusive/exclusive validity and explicit lifecycle evidence at one instant."""

    _, start = _timestamp(valid_from, "record.valid_from")
    end = None if valid_until is None else _timestamp(valid_until, "record.valid_until")[1]
    if as_of < start or (end is not None and as_of >= end):
        return False, base_status
    applicable = [
        (instant, change)
        for change in lifecycle
        if (instant := _timestamp(change.effective_at, "lifecycle.effective_at")[1]) <= as_of
    ]
    if not applicable:
        return True, base_status
    _, final = max(
        applicable, key=lambda item: (item[0], item[1].status, item[1].replacement_id or "")
    )
    return False, final.status


def parse_timestamp(value: object, path: str) -> tuple[str, datetime]:
    """Expose the shared strict RFC 3339 parser to traversal."""

    return _timestamp(value, path)


def fingerprint_document(value: object) -> str:
    """Return the shared canonical SHA-256 identity used by graph results."""

    return _fingerprint(value)


def _operation_document(
    attributes: Mapping[str, object], reference: EvidenceReference
) -> dict[str, Any]:
    _keys(attributes, {"document"}, set(), str(reference))
    return _object(attributes["document"], f"{reference}.document")


def _parse_entity(
    document: Mapping[str, object],
    enclosing: EvidenceReference | None,
    known_evidence: set[EvidenceReference] | None,
) -> ProjectedEntity:
    root = _normalized_document(document, "entity assertion")
    _keys(
        root,
        {
            "schema_version",
            "entity_id",
            "entity_type",
            "name",
            "first_observed_at",
            "evidence_refs",
        },
        {"aliases", "attributes"},
        "entity",
    )
    if root["schema_version"] != "praxisledger.entity/v1":
        raise GraphValidationError("entity.schema_version must be 'praxisledger.entity/v1'")
    aliases = _string_array(root.get("aliases", []), "entity.aliases", 512)
    return ProjectedEntity(
        entity_id=_identifier(root["entity_id"], "entity", "entity.entity_id"),
        entity_type=_type_name(root["entity_type"], "entity.entity_type"),
        name=_bounded_string(root["name"], 512, "entity.name"),
        aliases=aliases,
        first_observed_at=_timestamp(root["first_observed_at"], "entity.first_observed_at")[0],
        evidence_refs=_evidence_refs(
            root["evidence_refs"], "entity.evidence_refs", enclosing, known_evidence
        ),
        attributes_json=canonical_json(_object(root.get("attributes", {}), "entity.attributes")),
    )


def _parse_edge(
    document: Mapping[str, object],
    enclosing: EvidenceReference | None,
    known_evidence: set[EvidenceReference] | None,
) -> ProjectedEdge:
    root = _normalized_document(document, "edge assertion")
    _keys(
        root,
        {
            "schema_version",
            "edge_id",
            "source_entity_id",
            "target_entity_id",
            "relation_type",
            "valid_from",
            "valid_until",
            "confidence",
            "status",
            "evidence_refs",
        },
        {"supersedes_edge_ids"},
        "edge",
    )
    if root["schema_version"] != "praxisledger.graph_edge/v1":
        raise GraphValidationError("edge.schema_version must be 'praxisledger.graph_edge/v1'")
    if root["status"] != "active":
        raise GraphValidationError("asserted edge.status must be 'active'; use lifecycle evidence")
    valid_from, start = _timestamp(root["valid_from"], "edge.valid_from")
    valid_until, _ = _optional_end(root["valid_until"], start, "edge.valid_until")
    return ProjectedEdge(
        edge_id=_identifier(root["edge_id"], "edge", "edge.edge_id"),
        source_entity_id=_identifier(root["source_entity_id"], "entity", "edge.source_entity_id"),
        target_entity_id=_identifier(root["target_entity_id"], "entity", "edge.target_entity_id"),
        relation_type=_type_name(root["relation_type"], "edge.relation_type"),
        valid_from=valid_from,
        valid_until=valid_until,
        confidence=_confidence(root["confidence"], "edge.confidence"),
        evidence_refs=_evidence_refs(
            root["evidence_refs"], "edge.evidence_refs", enclosing, known_evidence
        ),
        supersedes_edge_ids=_identifier_array(
            root.get("supersedes_edge_ids", []), "edge", "edge.supersedes_edge_ids"
        ),
    )


def _parse_claim(
    document: Mapping[str, object],
    enclosing: EvidenceReference | None,
    known_evidence: set[EvidenceReference] | None,
) -> ProjectedClaim:
    root = _normalized_document(document, "claim assertion")
    _keys(
        root,
        {
            "schema_version",
            "claim_id",
            "subject_entity_id",
            "predicate",
            "object",
            "valid_from",
            "valid_until",
            "confidence",
            "status",
            "derived_at",
            "evidence_refs",
        },
        {"supersedes_claim_ids"},
        "claim",
    )
    if root["schema_version"] != "praxisledger.claim/v1":
        raise GraphValidationError("claim.schema_version must be 'praxisledger.claim/v1'")
    status = root["status"]
    if status not in {"accepted", "candidate"}:
        raise GraphValidationError(
            "asserted claim.status must be 'accepted' or 'candidate'; use lifecycle evidence"
        )
    valid_from, start = _timestamp(root["valid_from"], "claim.valid_from")
    valid_until, _ = _optional_end(root["valid_until"], start, "claim.valid_until")
    derived_at, derived = _timestamp(root["derived_at"], "claim.derived_at")
    if derived < start:
        raise GraphValidationError("claim.derived_at must not precede claim.valid_from")
    object_value = _object(root["object"], "claim.object")
    if set(object_value) == {"entity_id"}:
        _identifier(object_value["entity_id"], "entity", "claim.object.entity_id")
    elif set(object_value) != {"value"}:
        raise GraphValidationError("claim.object must contain exactly entity_id or value")
    return ProjectedClaim(
        claim_id=_identifier(root["claim_id"], "claim", "claim.claim_id"),
        subject_entity_id=_identifier(
            root["subject_entity_id"], "entity", "claim.subject_entity_id"
        ),
        predicate=_type_name(root["predicate"], "claim.predicate"),
        object_json=canonical_json(object_value),
        valid_from=valid_from,
        valid_until=valid_until,
        confidence=_confidence(root["confidence"], "claim.confidence"),
        status=cast(Literal["accepted", "candidate"], status),
        derived_at=derived_at,
        evidence_refs=_evidence_refs(
            root["evidence_refs"], "claim.evidence_refs", enclosing, known_evidence
        ),
        supersedes_claim_ids=_identifier_array(
            root.get("supersedes_claim_ids", []), "claim", "claim.supersedes_claim_ids"
        ),
    )


def _validate_graph_references(
    entities: Mapping[str, ProjectedEntity],
    edges: Mapping[str, ProjectedEdge],
    claims: Mapping[str, ProjectedClaim],
) -> None:
    for edge in edges.values():
        missing = {edge.source_entity_id, edge.target_entity_id} - entities.keys()
        if missing:
            raise GraphValidationError(
                f"edge {edge.edge_id} references missing entities: {sorted(missing)!r}"
            )
        for target in edge.supersedes_edge_ids:
            if target not in edges:
                raise GraphValidationError(f"edge {edge.edge_id} supersedes missing edge {target}")
    for claim in claims.values():
        missing = {claim.subject_entity_id} - entities.keys()
        object_value = claim.object_value()
        if "entity_id" in object_value:
            missing.add(cast(str, object_value["entity_id"]))
            missing -= entities.keys()
        if missing:
            raise GraphValidationError(
                f"claim {claim.claim_id} references missing entities: {sorted(missing)!r}"
            )
        for target in claim.supersedes_claim_ids:
            if target not in claims:
                raise GraphValidationError(
                    f"claim {claim.claim_id} supersedes missing claim {target}"
                )


def _resolve_lifecycle(
    edges: Mapping[str, ProjectedEdge],
    claims: Mapping[str, ProjectedClaim],
    raw: Sequence[_PendingLifecycle],
) -> tuple[dict[str, list[LifecycleChange]], dict[str, list[LifecycleChange]]]:
    changes: dict[str, dict[str, list[LifecycleChange]]] = {"edge": {}, "claim": {}}
    records: dict[str, Mapping[str, ProjectedEdge | ProjectedClaim]] = {
        "edge": edges,
        "claim": claims,
    }
    for kind, values in (("edge", edges), ("claim", claims)):
        for replacement in values.values():
            targets = (
                replacement.supersedes_edge_ids
                if isinstance(replacement, ProjectedEdge)
                else replacement.supersedes_claim_ids
            )
            for target in targets:
                changes[kind].setdefault(target, []).append(
                    LifecycleChange(
                        effective_at=replacement.valid_from,
                        status="superseded",
                        replacement_id=(
                            replacement.edge_id
                            if isinstance(replacement, ProjectedEdge)
                            else replacement.claim_id
                        ),
                        evidence_refs=replacement.evidence_refs,
                    )
                )
    for pending in raw:
        kind = pending.subject_kind
        target_id = pending.target_id
        status = pending.status
        replacement_id = pending.replacement_id
        effective_at = pending.effective_at
        record = records[kind].get(target_id)
        if record is None:
            raise GraphValidationError(f"{kind} lifecycle references missing {kind} {target_id}")
        if (
            _timestamp(effective_at, "lifecycle.effective_at")[1]
            < _timestamp(record.valid_from, f"{kind}.valid_from")[1]
        ):
            raise GraphValidationError(f"{kind} {target_id} lifecycle precedes its valid_from")
        if replacement_id is not None:
            replacement = records[kind].get(replacement_id)
            if replacement is None:
                raise GraphValidationError(
                    f"{kind} lifecycle references missing replacement {replacement_id}"
                )
            if replacement_id == target_id:
                raise GraphValidationError(f"{kind} {target_id} cannot supersede itself")
            if (
                _timestamp(effective_at, "lifecycle.effective_at")[1]
                < _timestamp(replacement.valid_from, f"replacement {kind}.valid_from")[1]
            ):
                raise GraphValidationError(
                    f"{kind} {target_id} supersession precedes replacement valid_from"
                )
        changes[kind].setdefault(target_id, []).append(
            LifecycleChange(
                effective_at=effective_at,
                status=status,
                replacement_id=replacement_id,
                evidence_refs=pending.evidence_refs,
            )
        )
    for kind, by_target in changes.items():
        for target_id, target_changes in by_target.items():
            if len(target_changes) > 1:
                raise GraphValidationError(
                    f"{kind} {target_id} has ambiguous duplicate lifecycle transitions"
                )
    return changes["edge"], changes["claim"]


def _validate_supersession_graph(
    records: Mapping[str, object], changes: Mapping[str, Sequence[LifecycleChange]], kind: str
) -> None:
    successors = {
        target: change.replacement_id
        for target, target_changes in changes.items()
        for change in target_changes
        if change.status == "superseded"
    }
    for start in records:
        seen: set[str] = set()
        current: str | None = start
        while current is not None:
            if current in seen:
                raise GraphValidationError(f"{kind} supersession graph contains a cycle")
            seen.add(current)
            current = successors.get(current)


def _validate_lifecycle(
    records: Mapping[str, ProjectedEdge] | Mapping[str, ProjectedClaim],
    changes: Mapping[str, Sequence[LifecycleChange]],
    kind: str,
    *,
    stored: bool,
) -> None:
    prefix = "stored " if stored else ""
    for target_id, target_changes in changes.items():
        if len(target_changes) > 1:
            raise GraphValidationError(f"{prefix}{kind} {target_id} has ambiguous lifecycle")
        record = records[target_id]
        change = target_changes[0]
        if (
            _timestamp(change.effective_at, f"{prefix}lifecycle.effective_at")[1]
            < _timestamp(record.valid_from, f"{prefix}{kind}.valid_from")[1]
        ):
            raise GraphValidationError(f"{prefix}{kind} lifecycle precedes valid_from")
        if change.status == "superseded":
            replacement = records.get(cast(str, change.replacement_id))
            if replacement is None or change.replacement_id == target_id:
                raise GraphValidationError(f"{prefix}{kind} replacement is invalid")
            if (
                _timestamp(change.effective_at, f"{prefix}lifecycle.effective_at")[1]
                < _timestamp(
                    replacement.valid_from,
                    f"{prefix}replacement {kind}.valid_from",
                )[1]
            ):
                raise GraphValidationError(
                    f"{prefix}{kind} supersession precedes replacement valid_from"
                )


def _validate_conflicts(
    claims: Mapping[str, ProjectedClaim], conflicts: Sequence[ClaimConflict]
) -> tuple[ClaimConflict, ...]:
    seen: set[tuple[str, str, str]] = set()
    for conflict in conflicts:
        left = claims.get(conflict.left_claim_id)
        right = claims.get(conflict.right_claim_id)
        if left is None or right is None:
            raise GraphValidationError("contradiction references a missing claim")
        if left.subject_entity_id != right.subject_entity_id or left.predicate != right.predicate:
            raise GraphValidationError(
                "contradictory claims must share a subject entity and predicate"
            )
        if left.object_json == right.object_json:
            raise GraphValidationError("contradictory claims must assert different objects")
        instant = _timestamp(conflict.effective_at, "conflict.effective_at")[1]
        if instant < max(
            _timestamp(left.valid_from, "left.valid_from")[1],
            _timestamp(right.valid_from, "right.valid_from")[1],
        ):
            raise GraphValidationError("contradiction precedes one of its claims")
        key = (conflict.left_claim_id, conflict.right_claim_id, conflict.effective_at)
        if key in seen:
            raise GraphValidationError("duplicate contradiction operation")
        seen.add(key)
    return tuple(sorted(conflicts))


def _edge_with_lifecycle(
    edge: ProjectedEdge, lifecycle: tuple[LifecycleChange, ...]
) -> ProjectedEdge:
    return ProjectedEdge(
        edge.edge_id,
        edge.source_entity_id,
        edge.target_entity_id,
        edge.relation_type,
        edge.valid_from,
        edge.valid_until,
        edge.confidence,
        edge.evidence_refs,
        edge.supersedes_edge_ids,
        lifecycle,
    )


def _claim_with_lifecycle(
    claim: ProjectedClaim, lifecycle: tuple[LifecycleChange, ...]
) -> ProjectedClaim:
    return ProjectedClaim(
        claim.claim_id,
        claim.subject_entity_id,
        claim.predicate,
        claim.object_json,
        claim.valid_from,
        claim.valid_until,
        claim.confidence,
        claim.status,
        claim.derived_at,
        claim.evidence_refs,
        claim.supersedes_claim_ids,
        lifecycle,
    )


def _parse_stored_edge(value: Mapping[str, object]) -> ProjectedEdge:
    root = _normalized_document(value, "stored edge")
    _keys(root, {"document", "lifecycle"}, set(), "stored edge")
    edge = _parse_edge(_object(root["document"], "stored edge.document"), None, None)
    lifecycle = _stored_lifecycle(root["lifecycle"], "edge")
    return _edge_with_lifecycle(edge, lifecycle)


def _parse_stored_claim(value: Mapping[str, object]) -> ProjectedClaim:
    root = _normalized_document(value, "stored claim")
    _keys(root, {"document", "lifecycle"}, set(), "stored claim")
    claim = _parse_claim(_object(root["document"], "stored claim.document"), None, None)
    lifecycle = _stored_lifecycle(root["lifecycle"], "claim")
    return _claim_with_lifecycle(claim, lifecycle)


def _stored_lifecycle(value: object, kind: str) -> tuple[LifecycleChange, ...]:
    values = _array(value, f"stored {kind}.lifecycle")
    changes: list[LifecycleChange] = []
    for index, item in enumerate(values):
        path = f"stored {kind}.lifecycle[{index}]"
        document = _object(item, path)
        status = document.get("status")
        if status == "retracted":
            _keys(document, {"effective_at", "status", "evidence_refs"}, set(), path)
            replacement = None
        elif status == "superseded":
            _keys(
                document,
                {"effective_at", "status", "replacement_id", "evidence_refs"},
                set(),
                path,
            )
            replacement = _identifier(document["replacement_id"], kind, f"{path}.replacement_id")
        else:
            raise GraphValidationError(f"{path}.status is invalid")
        changes.append(
            LifecycleChange(
                effective_at=_timestamp(document["effective_at"], f"{path}.effective_at")[0],
                status=cast(Literal["retracted", "superseded"], status),
                replacement_id=replacement,
                evidence_refs=_evidence_refs(
                    document["evidence_refs"], f"{path}.evidence_refs", None, None
                ),
            )
        )
    if changes != sorted(changes, key=_lifecycle_sort_key):
        raise GraphValidationError(f"stored {kind} lifecycle is not deterministic")
    return tuple(changes)


def _parse_stored_conflict(value: Mapping[str, object]) -> ClaimConflict:
    root = _normalized_document(value, "stored conflict")
    _keys(
        root,
        {"left_claim_id", "right_claim_id", "effective_at", "evidence_refs"},
        set(),
        "stored conflict",
    )
    left = _identifier(root["left_claim_id"], "claim", "stored conflict.left_claim_id")
    right = _identifier(root["right_claim_id"], "claim", "stored conflict.right_claim_id")
    if left >= right:
        raise GraphValidationError("stored conflict claim IDs are not canonical")
    return ClaimConflict(
        left,
        right,
        _timestamp(root["effective_at"], "stored conflict.effective_at")[0],
        _evidence_refs(root["evidence_refs"], "stored conflict.evidence_refs", None, None),
    )


def _evidence_refs(
    value: object,
    path: str,
    enclosing: EvidenceReference | None,
    known: set[EvidenceReference] | None,
) -> tuple[EvidenceReference, ...]:
    values = _array(value, path)
    if not values or len(values) > MAX_GRAPH_EVIDENCE_REFS:
        raise GraphValidationError(
            f"{path} must contain between 1 and {MAX_GRAPH_EVIDENCE_REFS} references"
        )
    references: list[EvidenceReference] = []
    for index, item in enumerate(values):
        reference = _object(item, f"{path}[{index}]")
        _keys(reference, {"event_id", "observation_id"}, set(), f"{path}[{index}]")
        references.append(
            EvidenceReference(
                _identifier(reference["event_id"], "event", f"{path}[{index}].event_id"),
                _identifier(
                    reference["observation_id"],
                    "observation",
                    f"{path}[{index}].observation_id",
                ),
            )
        )
    if len(references) != len(set(references)):
        raise GraphValidationError(f"{path} must contain unique references")
    ordered = tuple(sorted(references))
    if known is not None and not set(ordered) <= known:
        raise GraphValidationError(f"{path} contains a missing event/observation reference")
    if enclosing is not None and enclosing not in ordered:
        raise GraphValidationError(f"{path} must cite its enclosing reserved observation")
    return ordered


def _normalized_document(
    value: Mapping[str, object],
    path: str,
    error_type: type[GraphValidationError] = GraphValidationError,
) -> dict[str, Any]:
    try:
        encoded = json.dumps(
            dict(value), allow_nan=False, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        return parse_json_document(encoded, source=path)
    except (IngestionError, RecursionError, TypeError, ValueError, UnicodeEncodeError) as error:
        raise error_type(f"{path} must be bounded canonical JSON") from error


def _json_object(value: str, path: str) -> dict[str, Any]:
    try:
        document: object = json.loads(value)
    except (json.JSONDecodeError, RecursionError) as error:
        raise GraphStorageError(f"{path} is invalid JSON") from error
    if not isinstance(document, dict):
        raise GraphStorageError(f"{path} must be an object")
    return cast(dict[str, Any], document)


def _keys(
    value: Mapping[str, object],
    required: set[str],
    optional: set[str],
    path: str,
    error_type: type[GraphValidationError] = GraphValidationError,
) -> None:
    missing = required - value.keys()
    unexpected = value.keys() - required - optional
    if missing or unexpected:
        raise error_type(
            f"{path} fields are invalid; missing={sorted(missing)!r}, "
            f"unexpected={sorted(unexpected)!r}"
        )


def _object(
    value: object,
    path: str,
    error_type: type[GraphValidationError] = GraphValidationError,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise error_type(f"{path} must be an object")
    return cast(dict[str, Any], value)


def _array(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise GraphValidationError(f"{path} must be an array")
    return cast(list[object], value)


def _bounded_string(value: object, maximum: int, path: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise GraphValidationError(f"{path} must be a non-empty string of at most {maximum} chars")
    return value


def _identifier(
    value: object,
    kind: str,
    path: str,
    error_type: type[GraphValidationError] = GraphValidationError,
) -> str:
    if not isinstance(value, str) or _ID_PATTERNS[kind].fullmatch(value) is None:
        raise error_type(f"{path} is not a valid {kind} ID")
    return value


def _type_name(
    value: object,
    path: str,
    error_type: type[GraphValidationError] = GraphValidationError,
) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 128
        or _TYPE_PATTERN.fullmatch(value) is None
    ):
        raise error_type(f"{path} is not a valid type name")
    return value


def _bounded_integer(
    value: object,
    minimum: int,
    maximum: int,
    path: str,
    error_type: type[GraphValidationError] = GraphValidationError,
) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise error_type(f"{path} must be an integer between {minimum} and {maximum}")
    return value


def _timestamp(value: object, path: str) -> tuple[str, datetime]:
    if not isinstance(value, str) or _RFC3339_PATTERN.fullmatch(value) is None:
        raise GraphValidationError(f"{path} must be an RFC 3339 date-time with an offset")
    normalized = f"{value[:-1]}+00:00" if value[-1] in {"Z", "z"} else value
    leap_second = normalized[17:19] == "60"
    if leap_second:
        normalized = f"{normalized[:17]}59{normalized[19:]}"
    try:
        instant = datetime.fromisoformat(normalized)
        if leap_second:
            instant += timedelta(seconds=1)
    except (OverflowError, ValueError) as error:
        raise GraphValidationError(f"{path} must be a valid RFC 3339 date-time") from error
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise GraphValidationError(f"{path} must include a time-zone offset")
    return value, instant


def _optional_end(value: object, start: datetime, path: str) -> tuple[str | None, datetime | None]:
    if value is None:
        return None, None
    text, instant = _timestamp(value, path)
    if instant <= start:
        raise GraphValidationError(f"{path} must be later than valid_from")
    return text, instant


def _confidence(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GraphValidationError(f"{path} must be a finite number between 0 and 1")
    result = float(value)
    if not math.isfinite(result) or not 0 <= result <= 1:
        raise GraphValidationError(f"{path} must be a finite number between 0 and 1")
    return result


def _string_array(value: object, path: str, maximum: int) -> tuple[str, ...]:
    values = _array(value, path)
    result = tuple(
        _bounded_string(item, maximum, f"{path}[{index}]") for index, item in enumerate(values)
    )
    if len(result) != len(set(result)):
        raise GraphValidationError(f"{path} must contain unique strings")
    return result


def _identifier_array(value: object, kind: str, path: str) -> tuple[str, ...]:
    values = _array(value, path)
    if len(values) > MAX_PROJECTED_RECORDS:
        raise GraphResourceLimitError(f"{path} has too many IDs")
    result = tuple(_identifier(item, kind, f"{path}[{index}]") for index, item in enumerate(values))
    if len(result) != len(set(result)):
        raise GraphValidationError(f"{path} must contain unique IDs")
    return tuple(sorted(result))


def _insert_unique(target: dict[str, Any], identity: str, value: Any, kind: str) -> None:
    if identity in target:
        raise GraphValidationError(f"duplicate projected {kind} ID {identity}")
    target[identity] = value


def _limit(actual: int, maximum: int, label: str) -> None:
    if actual > maximum:
        raise GraphResourceLimitError(f"graph projection has {actual} {label}; limit is {maximum}")


def _require_unique_ids(values: Sequence[str] | Any, path: str) -> None:
    materialized = tuple(values)
    if len(materialized) != len(set(materialized)):
        raise GraphStorageError(f"{path} contain duplicate IDs")


def _fingerprint(value: object) -> str:
    return f"sha256:{hashlib.sha256(canonical_json(value).encode('utf-8')).hexdigest()}"


def _bounded_message(error: BaseException) -> str:
    message = str(error) or getattr(error, "code", "graph_failure")
    return message if len(message) <= 4_096 else f"{message[:4_093]}..."
