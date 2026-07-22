"""Bounded rule-planned reasoning over revision-bound retrieval and graph results."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from praxisledger.graph_projection import GraphValidationError, parse_timestamp
from praxisledger.graph_traversal import TraversalResult
from praxisledger.ingestion import (
    EvidenceEventRecord,
    IngestionError,
    parse_json_document,
)
from praxisledger.retrieval import (
    EvidenceSnapshot,
    RetrievalRequest,
    RetrievalResult,
    RetrievalValidationError,
    canonical_json,
    parse_retrieval_request,
)

REASON_POLICY_SCHEMA_VERSION_V1: Final = "praxisledger.reason_policy/v1"
REASON_POLICY_SCHEMA_VERSION: Final = "praxisledger.reason_policy/v2"
REASON_REQUEST_SCHEMA_VERSION: Final = "praxisledger.reason_request/v1"
REASON_RESULT_SCHEMA_VERSION_V1: Final = "praxisledger.reason_result/v1"
REASON_RESULT_SCHEMA_VERSION: Final = "praxisledger.reason_result/v2"
PLANNER_VERSION_V1: Final = "praxisledger.rule-planner/v1"
PLANNER_VERSION: Final = "praxisledger.rule-planner/v2"
DEFAULT_POLICY_ID_V1: Final = "reason_policy_default_v1"
DEFAULT_POLICY_ID: Final = "reason_policy_default_v2"
MAX_REASON_RESULT_BYTES: Final = 16 * 1024 * 1024
MAX_SELECTED_EVIDENCE: Final = 100
MAX_SOURCE_CLAIMS: Final = 100
MAX_ACTIVE_CONFLICTS: Final = 100
MAX_LIFECYCLE_DELTAS: Final = 100
MAX_CONTEXT_BYTES: Final = 4 * 1024 * 1024
MAX_ANSWER_CHARACTERS: Final = 10_000
MAX_QUERY_ENTITIES: Final = 32

_REQUEST_ID = re.compile(r"^rsn_[a-z0-9][a-z0-9._-]{0,127}$")
_QUERY_ID = re.compile(r"^qry_[a-z0-9][a-z0-9._-]{0,127}$")
_ENTITY_ID = re.compile(r"^ent_[a-z0-9][a-z0-9._-]{0,127}$")
_EVENT_ID = re.compile(r"^evt_[a-z0-9][a-z0-9._-]{0,127}$")
_OBSERVATION_ID = re.compile(r"^obs_[a-z0-9][a-z0-9._-]{0,127}$")
_CLAIM_ID = re.compile(r"^claim_[a-z0-9][a-z0-9._-]{0,127}$")
_TYPE_NAME = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_EXECUTION_ID = re.compile(r"^exec_[0-9a-f]{32}$")
_ANSWER_ID = re.compile(r"^ans_[0-9a-f]{32}$")
_RETRIEVAL_REQUEST_ID = re.compile(r"^ret_[a-z0-9][a-z0-9._-]{0,127}$")
_TRAVERSAL_REQUEST_ID = re.compile(r"^trav_[a-z0-9][a-z0-9._-]{0,127}$")
_EDGE_ID = re.compile(r"^edge_[a-z0-9][a-z0-9._-]{0,127}$")

type QueryClass = Literal[
    "capability_synthesis",
    "contradiction_supersession",
    "fact_recovery",
    "temporal_state",
]
type RetrievalMode = Literal["exact", "graph", "lexical", "temporal"]
type AnswerStatus = Literal["abstained", "answered", "no_evidence"]
type OutcomeCode = Literal[
    "abstained_active_conflict",
    "abstained_incompatible_claims",
    "abstained_low_confidence",
    "abstained_no_structured_claim",
    "abstained_query_multiplicity",
    "abstained_temporal_absence",
    "abstained_unsupported_claim_template",
    "answered_claims",
    "answered_supersession",
    "answered_temporal_claims",
    "no_evidence",
]
type OperatorName = Literal[
    "entity_resolution",
    "artifact_lookup",
    "chunk_retrieval",
    "graph_expansion",
    "time_filter",
    "lifecycle_fold",
    "contradiction_fold",
    "evidence_aggregation",
    "claim_derivation",
    "delta_computation",
    "answer_compilation",
    "abstention",
]

_QUERY_CLASSES: Final[tuple[QueryClass, ...]] = (
    "capability_synthesis",
    "contradiction_supersession",
    "fact_recovery",
    "temporal_state",
)
_MODE_ORDER: Final[tuple[RetrievalMode, ...]] = ("exact", "lexical", "graph", "temporal")
_OUTCOME_CODES: Final[tuple[OutcomeCode, ...]] = (
    "abstained_active_conflict",
    "abstained_incompatible_claims",
    "abstained_low_confidence",
    "abstained_no_structured_claim",
    "abstained_query_multiplicity",
    "abstained_temporal_absence",
    "abstained_unsupported_claim_template",
    "answered_claims",
    "answered_supersession",
    "answered_temporal_claims",
    "no_evidence",
)
_PLANS: Final[dict[QueryClass, tuple[OperatorName, ...]]] = {
    "fact_recovery": (
        "entity_resolution",
        "artifact_lookup",
        "chunk_retrieval",
        "graph_expansion",
        "time_filter",
        "lifecycle_fold",
        "contradiction_fold",
        "evidence_aggregation",
        "claim_derivation",
        "answer_compilation",
        "abstention",
    ),
    "temporal_state": (
        "entity_resolution",
        "artifact_lookup",
        "chunk_retrieval",
        "graph_expansion",
        "time_filter",
        "lifecycle_fold",
        "contradiction_fold",
        "evidence_aggregation",
        "claim_derivation",
        "delta_computation",
        "answer_compilation",
        "abstention",
    ),
    "contradiction_supersession": (
        "entity_resolution",
        "artifact_lookup",
        "chunk_retrieval",
        "graph_expansion",
        "time_filter",
        "lifecycle_fold",
        "contradiction_fold",
        "delta_computation",
        "evidence_aggregation",
        "claim_derivation",
        "answer_compilation",
        "abstention",
    ),
    "capability_synthesis": (
        "entity_resolution",
        "artifact_lookup",
        "chunk_retrieval",
        "graph_expansion",
        "time_filter",
        "lifecycle_fold",
        "contradiction_fold",
        "evidence_aggregation",
        "claim_derivation",
        "delta_computation",
        "answer_compilation",
        "abstention",
    ),
}


class ReasoningError(RuntimeError):
    """Stable base class for SDK and CLI reasoning failures."""

    code = "storage_failure"
    exit_code = 5


class ReasoningValidationError(ReasoningError, ValueError):
    """Raised when a request or stored capsule violates the closed contract."""

    code = "invalid_request"
    exit_code = 3


class ReasoningResourceLimitError(ReasoningValidationError):
    """Raised before bounded reasoning state would be exceeded."""

    code = "resource_limit"


class ReasoningRevisionMismatchError(ReasoningError):
    """Raised when a named source revision is not the current execution revision."""

    code = "revision_mismatch"
    exit_code = 4


class ReasoningReplayMismatchError(ReasoningError):
    """Raised when a stored execution cannot reproduce its authenticated result."""

    code = "replay_mismatch"
    exit_code = 4


class ReasoningExecutionConflictError(ReasoningError):
    """Raised when an immutable execution identity is reused for different bytes."""

    code = "execution_conflict"
    exit_code = 4


class ReasoningStorageError(ReasoningError):
    """Raised when a reasoning capsule cannot be persisted or restored safely."""


@dataclass(frozen=True, slots=True)
class Query:
    """Canonical typed form of the existing non-executable query/v1 envelope."""

    query_id: str
    query_text: str
    query_class: QueryClass
    modes: tuple[RetrievalMode, ...]
    limit: int
    as_of: str | None = None
    entity_ids: tuple[str, ...] = ()
    minimum_confidence: float | None = None

    def as_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "schema_version": "praxisledger.query/v1",
            "query_id": self.query_id,
            "query_text": self.query_text,
            "query_class": self.query_class,
            "retrieval": {"modes": list(self.modes), "limit": self.limit},
        }
        if self.as_of is not None:
            document["as_of"] = self.as_of
        if self.entity_ids:
            document["entity_ids"] = list(self.entity_ids)
        if self.minimum_confidence is not None:
            document["minimum_confidence"] = self.minimum_confidence
        return document


@dataclass(frozen=True, slots=True)
class ReasonRequest:
    """Named-revision execution request with explicit retrieval operands."""

    request_id: str
    ledger_revision: str
    query: Query
    retrieval_request: RetrievalRequest | None

    def as_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "schema_version": REASON_REQUEST_SCHEMA_VERSION,
            "request_id": self.request_id,
            "ledger_revision": self.ledger_revision,
            "query": self.query.as_dict(),
        }
        if self.retrieval_request is not None:
            document["retrieval_request"] = retrieval_request_document(self.retrieval_request)
        return document


@dataclass(frozen=True, slots=True)
class ReasonPolicy:
    """Inspection-only built-in rule policy; callers cannot submit a replacement."""

    schema_version: str = REASON_POLICY_SCHEMA_VERSION
    policy_id: str = DEFAULT_POLICY_ID
    planner_version: str = PLANNER_VERSION
    result_schema_version: str = REASON_RESULT_SCHEMA_VERSION
    plan_version: int = 2
    max_selected_evidence: int = MAX_SELECTED_EVIDENCE
    max_source_claims: int = MAX_SOURCE_CLAIMS
    max_active_conflicts: int = MAX_ACTIVE_CONFLICTS
    max_context_bytes: int = MAX_CONTEXT_BYTES
    max_answer_characters: int = MAX_ANSWER_CHARACTERS

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "policy_id": self.policy_id,
            "planner_version": self.planner_version,
            "plans": {name: list(_PLANS[name]) for name in _QUERY_CLASSES},
            "bounds": {
                "max_selected_evidence": self.max_selected_evidence,
                "max_source_claims": self.max_source_claims,
                "max_active_conflicts": self.max_active_conflicts,
                "max_context_bytes": self.max_context_bytes,
                "max_answer_characters": self.max_answer_characters,
                "max_graph_depth": 2,
            },
            "claim_policy": "structured_claims_only",
            "compression": "identity",
            "model_adapter": "disabled",
        }

    @property
    def is_v2(self) -> bool:
        return self.schema_version == REASON_POLICY_SCHEMA_VERSION

    @property
    def policy_fingerprint(self) -> str:
        return fingerprint(self.as_dict())


@dataclass(frozen=True, order=True, slots=True)
class SelectedEvidence:
    """One immutable observation selected by declared operators."""

    event_id: str
    observation_id: str
    content: str
    selected_by: tuple[OperatorName, ...]
    artifact_digest: str | None = None

    def citation_dict(self) -> dict[str, str]:
        citation = {"event_id": self.event_id, "observation_id": self.observation_id}
        if self.artifact_digest is not None:
            citation["artifact_digest"] = self.artifact_digest
        return citation

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.citation_dict(),
            "content": self.content,
            "selected_by": list(self.selected_by),
        }


@dataclass(frozen=True, slots=True)
class ContextRecord:
    """Fingerprint of the ordered context before or after identity compression."""

    evidence_refs: tuple[tuple[str, str, str | None], ...]
    byte_size: int
    content_digest: str

    def as_dict(self) -> dict[str, Any]:
        references: list[dict[str, str]] = []
        for event_id, observation_id, artifact_digest in self.evidence_refs:
            item = {"event_id": event_id, "observation_id": observation_id}
            if artifact_digest is not None:
                item["artifact_digest"] = artifact_digest
            references.append(item)
        return {
            "compression": "identity",
            "evidence_refs": references,
            "byte_size": self.byte_size,
            "content_digest": self.content_digest,
        }


@dataclass(frozen=True, order=True, slots=True)
class ActiveConflict:
    """One active unresolved conflict relevant to selected source claims."""

    left_claim_id: str
    right_claim_id: str
    effective_at: str
    evidence_refs: tuple[tuple[str, str], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "left_claim_id": self.left_claim_id,
            "right_claim_id": self.right_claim_id,
            "effective_at": self.effective_at,
            "evidence_refs": [
                {"event_id": event_id, "observation_id": observation_id}
                for event_id, observation_id in self.evidence_refs
            ],
        }


@dataclass(frozen=True, order=True, slots=True)
class LifecycleDelta:
    """One effective claim lifecycle transition, not a two-ledger diff."""

    claim_id: str
    status: Literal["retracted", "superseded"]
    effective_at: str
    replacement_claim_id: str | None
    evidence_refs: tuple[tuple[str, str], ...]

    def as_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "claim_id": self.claim_id,
            "status": self.status,
            "effective_at": self.effective_at,
            "evidence_refs": [
                {"event_id": event_id, "observation_id": observation_id}
                for event_id, observation_id in self.evidence_refs
            ],
        }
        if self.replacement_claim_id is not None:
            document["replacement_claim_id"] = self.replacement_claim_id
        return document


@dataclass(frozen=True, order=True, slots=True)
class LifecycleResolution:
    """One prior-to-replacement claim pair used by answer compilation."""

    prior_claim_id: str
    replacement_claim_id: str
    effective_at: str
    evidence_refs: tuple[tuple[str, str], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "effective_at": self.effective_at,
            "evidence_refs": [
                {"event_id": event_id, "observation_id": observation_id}
                for event_id, observation_id in self.evidence_refs
            ],
            "prior_claim_id": self.prior_claim_id,
            "replacement_claim_id": self.replacement_claim_id,
        }


@dataclass(frozen=True, slots=True)
class AnswerBasis:
    """Replay-authenticated structural basis for one v2 answer disposition."""

    outcome_code: OutcomeCode
    source_claim_ids: tuple[str, ...]
    lifecycle_resolutions: tuple[LifecycleResolution, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "lifecycle_resolutions": [
                resolution.as_dict() for resolution in self.lifecycle_resolutions
            ],
            "outcome_code": self.outcome_code,
            "source_claim_ids": list(self.source_claim_ids),
        }


@dataclass(frozen=True, slots=True)
class ReasonPlan:
    """Closed plan selected only from query class and built-in policy."""

    plan_id: str
    query_class: QueryClass
    operators: tuple[OperatorName, ...]
    policy_fingerprint: str
    requested_modes: tuple[RetrievalMode, ...]
    planner_version: str

    @property
    def plan_fingerprint(self) -> str:
        return fingerprint(self._document(include_fingerprint=False))

    def _document(self, *, include_fingerprint: bool) -> dict[str, Any]:
        document: dict[str, Any] = {
            "plan_id": self.plan_id,
            "query_class": self.query_class,
            "operators": list(self.operators),
            "requested_modes": list(self.requested_modes),
            "planner_version": self.planner_version,
            "policy_fingerprint": self.policy_fingerprint,
        }
        if include_fingerprint:
            document["plan_fingerprint"] = self.plan_fingerprint
        return document

    def as_dict(self) -> dict[str, Any]:
        return self._document(include_fingerprint=True)


@dataclass(frozen=True, slots=True)
class AnswerEnvelope:
    """Runtime-enforced strict subset of the existing answer/v1 contract."""

    answer_id: str
    query_id: str
    status: AnswerStatus
    text: str
    confidence: float
    citations: tuple[tuple[str, str, str | None], ...]
    derived_claim_ids: tuple[str, ...]
    compiled_at: str
    abstention_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        citations: list[dict[str, str]] = []
        for event_id, observation_id, artifact_digest in self.citations:
            citation = {"event_id": event_id, "observation_id": observation_id}
            if artifact_digest is not None:
                citation["artifact_digest"] = artifact_digest
            citations.append(citation)
        document: dict[str, Any] = {
            "schema_version": "praxisledger.answer/v1",
            "answer_id": self.answer_id,
            "query_id": self.query_id,
            "status": self.status,
            "text": self.text,
            "confidence": self.confidence,
            "citations": citations,
            "derived_claim_ids": list(self.derived_claim_ids),
            "compiled_at": self.compiled_at,
        }
        if self.abstention_reason is not None:
            document["abstention_reason"] = self.abstention_reason
        return document


@dataclass(frozen=True, slots=True)
class ReasonResult:
    """Complete immutable execution capsule and public successful result."""

    execution_id: str
    ledger_revision: str
    index_fingerprint: str | None
    graph_fingerprint: str | None
    request: ReasonRequest
    policy: ReasonPolicy
    plan: ReasonPlan
    retrieval_result_json: str | None
    traversal_result_json: str | None
    selected_evidence: tuple[SelectedEvidence, ...]
    source_claims_json: tuple[str, ...]
    active_conflicts: tuple[ActiveConflict, ...]
    lifecycle_deltas: tuple[LifecycleDelta, ...]
    pre_compression_context: ContextRecord
    post_compression_context: ContextRecord
    answer: AnswerEnvelope
    answer_basis: AnswerBasis | None = None

    @property
    def source_claims(self) -> tuple[dict[str, Any], ...]:
        return tuple(cast(dict[str, Any], json.loads(value)) for value in self.source_claims_json)

    @property
    def result_fingerprint(self) -> str:
        return fingerprint(self._document(include_fingerprint=False))

    def _document(self, *, include_fingerprint: bool) -> dict[str, Any]:
        document: dict[str, Any] = {
            "schema_version": self.policy.result_schema_version,
            "ok": True,
            "execution_id": self.execution_id,
            "ledger_revision": self.ledger_revision,
            "index_fingerprint": self.index_fingerprint,
            "graph_fingerprint": self.graph_fingerprint,
            "planner_version": self.policy.planner_version,
            "policy_id": self.policy.policy_id,
            "policy_fingerprint": self.policy.policy_fingerprint,
            "request": self.request.as_dict(),
            "plan": self.plan.as_dict(),
            "operator_results": {
                "retrieval": (
                    None
                    if self.retrieval_result_json is None
                    else json.loads(self.retrieval_result_json)
                ),
                "traversal": (
                    None
                    if self.traversal_result_json is None
                    else json.loads(self.traversal_result_json)
                ),
            },
            "selected_evidence": [item.as_dict() for item in self.selected_evidence],
            "source_claims": list(self.source_claims),
            "active_conflicts": [item.as_dict() for item in self.active_conflicts],
            "lifecycle_deltas": [item.as_dict() for item in self.lifecycle_deltas],
            "pre_compression_context": self.pre_compression_context.as_dict(),
            "post_compression_context": self.post_compression_context.as_dict(),
            "answer": self.answer.as_dict(),
            "model_execution": None,
        }
        if self.policy.is_v2:
            if self.answer_basis is None:
                raise ReasoningValidationError("v2 reason result has no answer basis")
            document["answer_basis"] = self.answer_basis.as_dict()
        elif self.answer_basis is not None:
            raise ReasoningValidationError("v1 reason result must not contain an answer basis")
        if include_fingerprint:
            document["result_fingerprint"] = self.result_fingerprint
        return document

    def as_dict(self) -> dict[str, Any]:
        document = self._document(include_fingerprint=True)
        encoded = canonical_json(document).encode("utf-8")
        if len(encoded) > MAX_REASON_RESULT_BYTES:
            raise ReasoningResourceLimitError(
                f"reason result exceeds {MAX_REASON_RESULT_BYTES} UTF-8 bytes"
            )
        return document


def default_reason_policy() -> ReasonPolicy:
    """Return the current built-in, inspection-only policy."""

    return ReasonPolicy()


def _reason_policy_v1() -> ReasonPolicy:
    """Return the frozen policy needed only to replay v1 execution capsules."""

    return ReasonPolicy(
        schema_version=REASON_POLICY_SCHEMA_VERSION_V1,
        policy_id=DEFAULT_POLICY_ID_V1,
        planner_version=PLANNER_VERSION_V1,
        result_schema_version=REASON_RESULT_SCHEMA_VERSION_V1,
        plan_version=1,
    )


def _validated_reason_policy(policy: ReasonPolicy | None) -> ReasonPolicy:
    selected = default_reason_policy() if policy is None else policy
    if not isinstance(selected, ReasonPolicy):
        raise TypeError("policy must be a ReasonPolicy")
    if selected not in {default_reason_policy(), _reason_policy_v1()}:
        raise ReasoningValidationError("only the built-in reason policy is supported")
    return selected


def parse_reason_request(document: Mapping[str, object]) -> ReasonRequest:
    """Validate a reason request and its unchanged nested public contracts."""

    root = _normalized_document(document, "reason request")
    _keys(
        root,
        required={"schema_version", "request_id", "ledger_revision", "query"},
        optional={"retrieval_request"},
        path="request",
    )
    if root["schema_version"] != REASON_REQUEST_SCHEMA_VERSION:
        raise ReasoningValidationError(
            f"request.schema_version must be {REASON_REQUEST_SCHEMA_VERSION!r}"
        )
    request_id = _pattern(root["request_id"], _REQUEST_ID, "request.request_id")
    revision = _pattern(root["ledger_revision"], _DIGEST, "request.ledger_revision")
    query = _parse_query(root["query"])
    retrieval_value = root.get("retrieval_request")
    if retrieval_value is None:
        retrieval = None
    else:
        retrieval = parse_retrieval_request(_object(retrieval_value, "request.retrieval_request"))
    _cross_validate_request(query, revision, retrieval)
    return ReasonRequest(request_id, revision, query, retrieval)


def retrieval_request_document(request: RetrievalRequest) -> dict[str, Any]:
    """Return the canonical public document for a validated retrieval request."""

    document: dict[str, Any] = {
        "schema_version": "praxisledger.retrieval_request/v1",
        "request_id": request.request_id,
        "limit": request.limit,
    }
    if request.ledger_revision is not None:
        document["ledger_revision"] = request.ledger_revision
    if request.exact:
        exact: list[dict[str, str]] = []
        for selector in request.exact:
            item = {"kind": selector.kind, "id": selector.source_id}
            if selector.event_id is not None:
                item["event_id"] = selector.event_id
            exact.append(item)
        document["exact"] = exact
    if request.lexical is not None:
        document["lexical"] = {
            "match": request.lexical.match,
            "terms": list(request.lexical.terms),
            "phrases": list(request.lexical.phrases),
        }
    if not request.filters.is_empty:
        document["filters"] = {
            "event_types": list(request.filters.event_types),
            "observation_kinds": list(request.filters.observation_kinds),
            "media_types": list(request.filters.media_types),
        }
    return document


def build_reason_plan(request: ReasonRequest, policy: ReasonPolicy | None = None) -> ReasonPlan:
    """Select the only declared chain for the request's query class."""

    if not isinstance(request, ReasonRequest):
        raise TypeError("request must be a ReasonRequest")
    canonical_request = parse_reason_request(request.as_dict())
    selected_policy = _validated_reason_policy(policy)
    return ReasonPlan(
        plan_id=(f"plan_{canonical_request.query.query_class}_v{selected_policy.plan_version}"),
        query_class=canonical_request.query.query_class,
        operators=_PLANS[canonical_request.query.query_class],
        policy_fingerprint=selected_policy.policy_fingerprint,
        requested_modes=canonical_request.query.modes,
        planner_version=selected_policy.planner_version,
    )


def reason_requires_traversal(request: ReasonRequest, policy: ReasonPolicy | None = None) -> bool:
    """Return the policy-owned graph-dispatch decision for one parsed request."""

    if not isinstance(request, ReasonRequest):
        raise TypeError("request must be a ReasonRequest")
    selected_policy = _validated_reason_policy(policy)
    if {"graph", "temporal"}.intersection(request.query.modes):
        return True
    return bool(selected_policy.is_v2 and request.query.as_of and request.query.entity_ids)


def traversal_request_document(
    request: ReasonRequest, graph_fingerprint: str, policy: ReasonPolicy | None = None
) -> dict[str, Any]:
    """Build the policy-owned bounded traversal request for a reason execution."""

    if not isinstance(request, ReasonRequest):
        raise TypeError("request must be a ReasonRequest")
    canonical_request = parse_reason_request(request.as_dict())
    selected_policy = _validated_reason_policy(policy)
    _pattern(graph_fingerprint, _DIGEST, "graph_fingerprint")
    if not reason_requires_traversal(canonical_request, selected_policy):
        raise ReasoningValidationError("the selected reason policy does not require traversal")
    if canonical_request.query.as_of is None or not canonical_request.query.entity_ids:
        raise ReasoningValidationError("graph and temporal reasoning require as_of and entity_ids")
    depth = 2 if canonical_request.query.query_class == "capability_synthesis" else 0
    include_inactive = canonical_request.query.query_class in {
        "contradiction_supersession",
        "temporal_state",
    }
    digest = hashlib.sha256(
        canonical_json(canonical_request.as_dict()).encode("utf-8")
    ).hexdigest()[:24]
    return {
        "schema_version": "praxisledger.traversal_request/v1",
        "request_id": f"trav_reason_{digest}",
        "graph_fingerprint": graph_fingerprint,
        "start_entity_ids": list(canonical_request.query.entity_ids),
        "as_of": canonical_request.query.as_of,
        "direction": "both",
        "max_depth": depth,
        "max_entities": max(
            len(canonical_request.query.entity_ids),
            min(1_000, canonical_request.query.limit * 5),
        ),
        "max_edges": min(5_000, canonical_request.query.limit * 10),
        "max_claims": min(1_000, max(2, canonical_request.query.limit)),
        "relation_types": [],
        "include_inactive": include_inactive,
    }


def build_reason_result(
    request: ReasonRequest,
    evidence_snapshot: EvidenceSnapshot,
    *,
    retrieval_result: RetrievalResult | None,
    traversal_result: TraversalResult | None,
    index_fingerprint: str | None,
    graph_fingerprint: str | None,
    policy: ReasonPolicy | None = None,
) -> ReasonResult:
    """Aggregate exact operator outputs into one deterministic execution capsule."""

    selected_policy = _validated_reason_policy(policy)
    canonical_request = parse_reason_request(request.as_dict())
    if evidence_snapshot.ledger_revision != canonical_request.ledger_revision:
        raise ReasoningRevisionMismatchError(
            f"reason request names {canonical_request.ledger_revision}, "
            f"current ledger is {evidence_snapshot.ledger_revision}"
        )
    if (
        retrieval_result is not None
        and retrieval_result.ledger_revision != canonical_request.ledger_revision
    ):
        raise ReasoningRevisionMismatchError("retrieval result does not match the reason revision")
    if traversal_result is not None:
        if traversal_result.ledger_revision != canonical_request.ledger_revision:
            raise ReasoningRevisionMismatchError(
                "traversal result does not match the reason revision"
            )
        if graph_fingerprint != traversal_result.graph_fingerprint:
            raise ReasoningValidationError("traversal result does not match graph_fingerprint")
        if traversal_result.as_of != canonical_request.query.as_of:
            raise ReasoningValidationError("traversal result does not match the query as_of")
    if (
        retrieval_result is not None
        and canonical_request.retrieval_request is not None
        and retrieval_result.request_id != canonical_request.retrieval_request.request_id
    ):
        raise ReasoningValidationError("retrieval result does not match the declared request")
    _validate_operator_presence(
        canonical_request,
        selected_policy,
        retrieval_present=retrieval_result is not None,
        traversal_present=traversal_result is not None,
        index_fingerprint=index_fingerprint,
        graph_fingerprint=graph_fingerprint,
    )
    retrieval_document = None if retrieval_result is None else retrieval_result.as_dict()
    traversal_document = None if traversal_result is None else traversal_result.as_dict()
    if retrieval_document is not None:
        _validate_retrieval_operator_result(retrieval_document, canonical_request)
    if traversal_document is not None:
        _validate_traversal_operator_result(
            traversal_document,
            canonical_request,
            cast(str, graph_fingerprint),
            selected_policy,
        )

    plan = build_reason_plan(canonical_request, selected_policy)
    retrieval_json = None if retrieval_document is None else canonical_json(retrieval_document)
    traversal_json = None if traversal_document is None else canonical_json(traversal_document)
    execution_id = _execution_id(
        canonical_request,
        plan,
        retrieval_json,
        traversal_json,
        index_fingerprint,
        graph_fingerprint,
    )
    selected, source_claims, conflicts, deltas = _aggregate_execution(
        canonical_request,
        evidence_snapshot.events,
        retrieval_result,
        traversal_result,
        selected_policy,
    )
    context = _context_record(selected, selected_policy)
    answer, answer_basis = _compile_answer_with_basis(
        execution_id,
        canonical_request.query,
        selected,
        source_claims,
        conflicts,
        deltas,
        _has_temporal_candidates(retrieval_result, traversal_result),
        selected_policy,
    )
    result = ReasonResult(
        execution_id=execution_id,
        ledger_revision=canonical_request.ledger_revision,
        index_fingerprint=index_fingerprint,
        graph_fingerprint=graph_fingerprint,
        request=canonical_request,
        policy=selected_policy,
        plan=plan,
        retrieval_result_json=retrieval_json,
        traversal_result_json=traversal_json,
        selected_evidence=selected,
        source_claims_json=tuple(canonical_json(claim) for claim in source_claims),
        active_conflicts=conflicts,
        lifecycle_deltas=deltas,
        pre_compression_context=context,
        post_compression_context=context,
        answer=answer,
        answer_basis=answer_basis,
    )
    result.as_dict()
    return result


def parse_reason_result(document: Mapping[str, object]) -> ReasonResult:
    """Restore and authenticate one stored successful execution capsule."""

    try:
        return _parse_reason_result(document)
    except ReasoningReplayMismatchError, ReasoningResourceLimitError:
        raise
    except (ReasoningValidationError, RetrievalValidationError) as error:
        raise ReasoningReplayMismatchError(str(error)) from error


def _parse_reason_result(document: Mapping[str, object]) -> ReasonResult:
    """Implementation for the replay-specific public error boundary."""

    root = _normalized_large_document(document, "reason result")
    schema_version = root.get("schema_version")
    if schema_version == REASON_RESULT_SCHEMA_VERSION_V1:
        policy = _reason_policy_v1()
        version_fields: set[str] = set()
    elif schema_version == REASON_RESULT_SCHEMA_VERSION:
        policy = default_reason_policy()
        version_fields = {"answer_basis"}
    else:
        raise ReasoningReplayMismatchError("stored reason result schema is not supported")
    _keys(
        root,
        required={
            "schema_version",
            "ok",
            "execution_id",
            "ledger_revision",
            "index_fingerprint",
            "graph_fingerprint",
            "planner_version",
            "policy_id",
            "policy_fingerprint",
            "request",
            "plan",
            "operator_results",
            "selected_evidence",
            "source_claims",
            "active_conflicts",
            "lifecycle_deltas",
            "pre_compression_context",
            "post_compression_context",
            "answer",
            "model_execution",
            "result_fingerprint",
        }
        | version_fields,
        optional=set(),
        path="result",
    )
    if root["ok"] is not True:
        raise ReasoningReplayMismatchError("stored reason result is not a successful capsule")
    if root["model_execution"] is not None:
        raise ReasoningReplayMismatchError("default execution must not contain model output")
    if (
        root["planner_version"] != policy.planner_version
        or root["policy_id"] != policy.policy_id
        or root["policy_fingerprint"] != policy.policy_fingerprint
    ):
        raise ReasoningReplayMismatchError("stored reason policy identity is not supported")
    request = parse_reason_request(_object(root["request"], "result.request"))
    ledger_revision = _pattern(root["ledger_revision"], _DIGEST, "result.ledger_revision")
    if ledger_revision != request.ledger_revision:
        raise ReasoningReplayMismatchError("stored result and request revisions differ")
    index_fingerprint = _optional_digest(root["index_fingerprint"], "result.index_fingerprint")
    graph_fingerprint = _optional_digest(root["graph_fingerprint"], "result.graph_fingerprint")
    plan = _parse_plan(root["plan"], request, policy)
    operator_results = _object(root["operator_results"], "result.operator_results")
    _keys(
        operator_results,
        required={"retrieval", "traversal"},
        optional=set(),
        path="result.operator_results",
    )
    retrieval_document = _optional_operator_document(operator_results["retrieval"], "retrieval")
    traversal_document = _optional_operator_document(operator_results["traversal"], "traversal")
    _validate_operator_presence(
        request,
        policy,
        retrieval_present=retrieval_document is not None,
        traversal_present=traversal_document is not None,
        index_fingerprint=index_fingerprint,
        graph_fingerprint=graph_fingerprint,
    )
    if retrieval_document is not None:
        _validate_retrieval_operator_result(retrieval_document, request)
    if traversal_document is not None:
        _validate_traversal_operator_result(
            traversal_document,
            request,
            cast(str, graph_fingerprint),
            policy,
        )
    retrieval_json = None if retrieval_document is None else canonical_json(retrieval_document)
    traversal_json = None if traversal_document is None else canonical_json(traversal_document)
    execution_id = _pattern(root["execution_id"], _EXECUTION_ID, "result.execution_id")
    expected_execution_id = _execution_id(
        request,
        plan,
        retrieval_json,
        traversal_json,
        index_fingerprint,
        graph_fingerprint,
    )
    if execution_id != expected_execution_id:
        raise ReasoningReplayMismatchError("stored execution identity does not match its inputs")
    selected = _parse_selected_evidence(root["selected_evidence"], plan)
    source_claims = _parse_source_claims(root["source_claims"])
    conflicts = _parse_conflicts(root["active_conflicts"])
    deltas = _parse_deltas(root["lifecycle_deltas"])
    _validate_operator_result_links(
        retrieval_document,
        traversal_document,
        selected,
        source_claims,
        conflicts,
        deltas,
        request,
        policy,
    )
    context = _context_record(selected, policy)
    if root["pre_compression_context"] != context.as_dict():
        raise ReasoningReplayMismatchError("stored pre-compression context does not authenticate")
    if root["post_compression_context"] != context.as_dict():
        raise ReasoningReplayMismatchError("stored post-compression context is not identity output")
    answer = _parse_answer(root["answer"])
    answer_basis = (
        None
        if not policy.is_v2
        else _parse_answer_basis(root["answer_basis"], source_claims, deltas)
    )
    recomputed, recomputed_basis = _compile_answer_with_basis(
        execution_id,
        request.query,
        selected,
        source_claims,
        conflicts,
        deltas,
        _stored_temporal_candidates(retrieval_document, traversal_document),
        policy,
    )
    if answer.as_dict() != recomputed.as_dict():
        raise ReasoningReplayMismatchError("stored answer does not reproduce from its capsule")
    if answer_basis != recomputed_basis:
        raise ReasoningReplayMismatchError(
            "stored answer basis does not reproduce from its capsule"
        )
    result = ReasonResult(
        execution_id=execution_id,
        ledger_revision=ledger_revision,
        index_fingerprint=index_fingerprint,
        graph_fingerprint=graph_fingerprint,
        request=request,
        policy=policy,
        plan=plan,
        retrieval_result_json=retrieval_json,
        traversal_result_json=traversal_json,
        selected_evidence=selected,
        source_claims_json=tuple(canonical_json(claim) for claim in source_claims),
        active_conflicts=conflicts,
        lifecycle_deltas=deltas,
        pre_compression_context=context,
        post_compression_context=context,
        answer=answer,
        answer_basis=answer_basis,
    )
    supplied = _pattern(root["result_fingerprint"], _DIGEST, "result.result_fingerprint")
    if supplied != result.result_fingerprint:
        raise ReasoningReplayMismatchError("stored result fingerprint does not authenticate")
    return result


def parse_reason_result_bytes(data: bytes) -> ReasonResult:
    """Parse one bounded UTF-8 stored capsule while rejecting duplicate keys."""

    if not isinstance(data, bytes):
        raise TypeError("stored reason result must be bytes")
    if len(data) > MAX_REASON_RESULT_BYTES:
        raise ReasoningResourceLimitError(
            f"stored reason result exceeds {MAX_REASON_RESULT_BYTES} UTF-8 bytes"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ReasoningReplayMismatchError("stored reason result is not UTF-8") from error

    def object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ReasoningReplayMismatchError(
                    f"stored reason result has duplicate object key {key!r}"
                )
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise ReasoningReplayMismatchError(f"stored reason result contains non-JSON number {value}")

    try:
        value: object = json.loads(
            text, object_pairs_hook=object_pairs, parse_constant=reject_constant
        )
    except ReasoningError:
        raise
    except (RecursionError, json.JSONDecodeError, ValueError) as error:
        raise ReasoningReplayMismatchError("stored reason result is not bounded JSON") from error
    if not isinstance(value, dict):
        raise ReasoningReplayMismatchError("stored reason result must be an object")
    _preflight_tree(value)
    return parse_reason_result(cast(dict[str, object], value))


def replay_reason_result(result: ReasonResult | Mapping[str, object]) -> ReasonResult:
    """Revalidate and rerun pure answer compilation for one execution capsule."""

    document = result.as_dict() if isinstance(result, ReasonResult) else result
    return parse_reason_result(document)


def reasoning_failure_document(
    error: BaseException, *, request_id: str | None = None
) -> dict[str, Any]:
    """Return the public error branch with a bounded stable message."""

    code = getattr(error, "code", "storage_failure")
    message = str(error) or error.__class__.__name__
    if len(message) > 4_096:
        message = f"{message[:4_093]}..."
    document: dict[str, Any] = {
        "schema_version": REASON_RESULT_SCHEMA_VERSION,
        "ok": False,
        "error": {"code": code, "message": message},
    }
    if request_id is not None and _REQUEST_ID.fullmatch(request_id):
        document["request_id"] = request_id
    return document


def fingerprint(value: object) -> str:
    """Return the shared canonical SHA-256 identity for reasoning documents."""

    encoded = canonical_json(value).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _parse_query(value: object) -> Query:
    root = _object(value, "request.query")
    _keys(
        root,
        required={"schema_version", "query_id", "query_text", "query_class", "retrieval"},
        optional={"as_of", "entity_ids", "minimum_confidence"},
        path="request.query",
    )
    if root["schema_version"] != "praxisledger.query/v1":
        raise ReasoningValidationError(
            "request.query.schema_version must be 'praxisledger.query/v1'"
        )
    query_id = _pattern(root["query_id"], _QUERY_ID, "request.query.query_id")
    query_text = _bounded_string(root["query_text"], 10_000, "request.query.query_text")
    query_class_value = root["query_class"]
    if query_class_value not in _QUERY_CLASSES:
        raise ReasoningValidationError("request.query.query_class is not supported")
    query_class = cast(QueryClass, query_class_value)
    retrieval = _object(root["retrieval"], "request.query.retrieval")
    _keys(
        retrieval,
        required={"modes", "limit"},
        optional=set(),
        path="request.query.retrieval",
    )
    mode_values = _array(retrieval["modes"], "request.query.retrieval.modes")
    if not 1 <= len(mode_values) <= len(_MODE_ORDER):
        raise ReasoningValidationError("request.query.retrieval.modes must contain 1 to 4 values")
    if any(mode not in _MODE_ORDER for mode in mode_values):
        raise ReasoningValidationError("request.query.retrieval.modes contains an unsupported mode")
    if len(set(cast(Sequence[object], mode_values))) != len(mode_values):
        raise ReasoningValidationError("request.query.retrieval.modes must be unique")
    modes = tuple(mode for mode in _MODE_ORDER if mode in mode_values)
    limit = _integer(retrieval["limit"], 1, 100, "request.query.retrieval.limit")
    as_of_value = root.get("as_of")
    if as_of_value is None:
        as_of = None
    else:
        try:
            as_of = parse_timestamp(as_of_value, "request.query.as_of")[0]
        except GraphValidationError as error:
            raise ReasoningValidationError(str(error)) from error
    entity_values = _array(root.get("entity_ids", []), "request.query.entity_ids")
    if len(entity_values) > MAX_QUERY_ENTITIES:
        raise ReasoningResourceLimitError(
            f"request.query.entity_ids has more than {MAX_QUERY_ENTITIES} values"
        )
    entities = tuple(
        sorted(
            _pattern(item, _ENTITY_ID, f"request.query.entity_ids[{index}]")
            for index, item in enumerate(entity_values)
        )
    )
    if len(set(entities)) != len(entities):
        raise ReasoningValidationError("request.query.entity_ids must be unique")
    confidence_value = root.get("minimum_confidence")
    if confidence_value is None:
        confidence = None
    elif isinstance(confidence_value, bool) or not isinstance(confidence_value, (int, float)):
        raise ReasoningValidationError("request.query.minimum_confidence must be a number")
    else:
        confidence = float(confidence_value)
        if not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ReasoningValidationError(
                "request.query.minimum_confidence must be between 0 and 1"
            )
    _validate_query_shape(query_class, modes, as_of, entities)
    return Query(query_id, query_text, query_class, modes, limit, as_of, entities, confidence)


def _validate_query_shape(
    query_class: QueryClass,
    modes: tuple[RetrievalMode, ...],
    as_of: str | None,
    entities: tuple[str, ...],
) -> None:
    mode_set = set(modes)
    if query_class == "fact_recovery" and not mode_set.intersection({"exact", "lexical"}):
        raise ReasoningValidationError("fact_recovery requires exact or lexical mode")
    if query_class == "temporal_state" and "temporal" not in mode_set:
        raise ReasoningValidationError("temporal_state requires temporal mode")
    if query_class == "contradiction_supersession" and not {"graph", "temporal"} <= mode_set:
        raise ReasoningValidationError(
            "contradiction_supersession requires graph and temporal modes"
        )
    if query_class == "capability_synthesis" and (
        not {"graph", "temporal"} <= mode_set or not mode_set.intersection({"exact", "lexical"})
    ):
        raise ReasoningValidationError(
            "capability_synthesis requires graph, temporal, and exact or lexical mode"
        )
    if mode_set.intersection({"graph", "temporal"}) and (as_of is None or not entities):
        raise ReasoningValidationError("graph and temporal modes require as_of and entity_ids")


def _cross_validate_request(
    query: Query, revision: str, retrieval: RetrievalRequest | None
) -> None:
    exact_enabled = "exact" in query.modes
    lexical_enabled = "lexical" in query.modes
    if exact_enabled or lexical_enabled:
        if retrieval is None:
            raise ReasoningValidationError(
                "exact and lexical modes require explicit retrieval_request operands"
            )
        if retrieval.ledger_revision != revision:
            raise ReasoningValidationError(
                "retrieval_request.ledger_revision must equal request.ledger_revision"
            )
        if retrieval.limit != query.limit:
            raise ReasoningValidationError(
                "retrieval_request.limit must equal query retrieval limit"
            )
        if exact_enabled != bool(retrieval.exact):
            raise ReasoningValidationError(
                "exact mode and exact selectors must be declared together"
            )
        if lexical_enabled != (retrieval.lexical is not None):
            raise ReasoningValidationError(
                "lexical mode and lexical clause must be declared together"
            )
    elif retrieval is not None:
        raise ReasoningValidationError(
            "retrieval_request is not allowed without exact or lexical mode"
        )


def _validate_operator_presence(
    request: ReasonRequest,
    policy: ReasonPolicy,
    *,
    retrieval_present: bool,
    traversal_present: bool,
    index_fingerprint: str | None,
    graph_fingerprint: str | None,
) -> None:
    expects_retrieval = request.retrieval_request is not None
    expects_traversal = reason_requires_traversal(request, policy)
    expects_index = "lexical" in request.query.modes
    if retrieval_present != expects_retrieval:
        raise ReasoningValidationError("retrieval operator presence does not match the request")
    if traversal_present != expects_traversal:
        raise ReasoningValidationError("traversal operator presence does not match the request")
    if (index_fingerprint is not None) != expects_index:
        raise ReasoningValidationError("index fingerprint presence does not match lexical mode")
    if (graph_fingerprint is not None) != expects_traversal:
        raise ReasoningValidationError("graph fingerprint presence does not match graph modes")


def _aggregate_execution(
    request: ReasonRequest,
    events: Sequence[EvidenceEventRecord],
    retrieval: RetrievalResult | None,
    traversal: TraversalResult | None,
    policy: ReasonPolicy,
) -> tuple[
    tuple[SelectedEvidence, ...],
    tuple[dict[str, Any], ...],
    tuple[ActiveConflict, ...],
    tuple[LifecycleDelta, ...],
]:
    observation_map = {
        (event.event_id, observation.observation_id): (event, observation)
        for event in events
        for observation in event.observations
    }
    selected_by_ref: dict[tuple[str, str], set[OperatorName]] = {}

    def select(event_id: str, observation_id: str, operator: OperatorName) -> None:
        if (event_id, observation_id) not in observation_map:
            raise ReasoningValidationError(
                f"selected citation does not resolve: {event_id}/{observation_id}"
            )
        selected_by_ref.setdefault((event_id, observation_id), set()).add(operator)

    if retrieval is not None:
        for hit in retrieval.hits:
            operator: OperatorName = (
                "artifact_lookup" if "exact" in hit.stages else "chunk_retrieval"
            )
            for citation in hit.citations:
                reference = _observation_reference(citation)
                if reference is None:
                    continue
                event, _ = observation_map.get(reference, (None, None))
                if event is not None and _event_is_visible(event, request.query.as_of):
                    select(*reference, operator)

    retrieval_refs = set(selected_by_ref)
    all_claims: dict[str, tuple[dict[str, Any], tuple[tuple[str, str], ...]]] = {}
    active_claims: dict[str, tuple[dict[str, Any], tuple[tuple[str, str], ...]]] = {}
    deltas: list[LifecycleDelta] = []
    if traversal is not None:
        for item in traversal.claims:
            claim_refs = _bounded_live_reference_pairs(
                tuple(
                    (reference.event_id, reference.observation_id)
                    for reference in item.claim.evidence_refs
                ),
                "traversal claim evidence_refs",
            )
            document = _validate_claim_document(item.claim.document())
            all_claims[item.claim.claim_id] = (document, claim_refs)
            if item.active:
                active_claims[item.claim.claim_id] = (document, claim_refs)
            for change in item.claim.lifecycle:
                if request.query.as_of is None or not _at_or_before(
                    change.effective_at, request.query.as_of
                ):
                    continue
                change_refs = _bounded_live_reference_pairs(
                    tuple(
                        (reference.event_id, reference.observation_id)
                        for reference in change.evidence_refs
                    ),
                    "traversal lifecycle evidence_refs",
                )
                delta = LifecycleDelta(
                    claim_id=item.claim.claim_id,
                    status=change.status,
                    effective_at=change.effective_at,
                    replacement_claim_id=change.replacement_id,
                    evidence_refs=change_refs,
                )
                deltas.append(delta)
                for event_id, observation_id in delta.evidence_refs:
                    select(event_id, observation_id, "delta_computation")
    if len(deltas) > MAX_LIFECYCLE_DELTAS:
        raise ReasoningResourceLimitError(
            f"reasoning produced more than {MAX_LIFECYCLE_DELTAS} lifecycle deltas"
        )
    deltas = sorted(set(deltas))

    candidate_conflicts: list[ActiveConflict] = []
    if traversal is not None:
        for conflict in traversal.conflicts:
            if (
                conflict.left_claim_id not in active_claims
                or conflict.right_claim_id not in active_claims
            ):
                continue
            item = ActiveConflict(
                left_claim_id=conflict.left_claim_id,
                right_claim_id=conflict.right_claim_id,
                effective_at=conflict.effective_at,
                evidence_refs=_bounded_live_reference_pairs(
                    tuple(
                        (reference.event_id, reference.observation_id)
                        for reference in conflict.evidence_refs
                    ),
                    "traversal conflict evidence_refs",
                ),
            )
            candidate_conflicts.append(item)

    selected_claim_ids = set(active_claims)
    if retrieval is not None:
        selected_claim_ids = {
            claim_id
            for claim_id, (_, claim_refs) in active_claims.items()
            if set(claim_refs).intersection(retrieval_refs)
        }
    changed = True
    while changed:
        changed = False
        for conflict in candidate_conflicts:
            endpoints = {conflict.left_claim_id, conflict.right_claim_id}
            if selected_claim_ids.intersection(endpoints) and not endpoints <= selected_claim_ids:
                selected_claim_ids.update(endpoints)
                changed = True

    if policy.is_v2 and request.query.query_class == "contradiction_supersession":
        for delta in deltas:
            if (
                delta.status == "superseded"
                and delta.replacement_claim_id in selected_claim_ids
                and delta.claim_id in all_claims
            ):
                selected_claim_ids.add(delta.claim_id)

    conflicts = sorted(
        {
            conflict
            for conflict in candidate_conflicts
            if conflict.left_claim_id in selected_claim_ids
            and conflict.right_claim_id in selected_claim_ids
        }
    )
    if len(conflicts) > policy.max_active_conflicts:
        raise ReasoningResourceLimitError(
            f"reasoning produced more than {policy.max_active_conflicts} active conflicts"
        )
    for conflict in conflicts:
        for event_id, observation_id in conflict.evidence_refs:
            select(event_id, observation_id, "contradiction_fold")

    selected_claims = all_claims if policy.is_v2 else active_claims
    source_claims = [selected_claims[claim_id][0] for claim_id in sorted(selected_claim_ids)]
    if len(source_claims) > policy.max_source_claims:
        raise ReasoningResourceLimitError(
            f"reasoning selected more than {policy.max_source_claims} source claims"
        )
    for claim_id in sorted(selected_claim_ids):
        for event_id, observation_id in selected_claims[claim_id][1]:
            select(event_id, observation_id, "evidence_aggregation")
            select(event_id, observation_id, "claim_derivation")

    if len(selected_by_ref) > policy.max_selected_evidence:
        raise ReasoningResourceLimitError(
            f"reasoning selected more than {policy.max_selected_evidence} evidence items"
        )
    selected: list[SelectedEvidence] = []
    for (event_id, observation_id), operators in sorted(selected_by_ref.items()):
        event, observation = observation_map[(event_id, observation_id)]
        artifact_digest = event.artifact_digests[0] if len(event.artifact_digests) == 1 else None
        selected.append(
            SelectedEvidence(
                event_id=event_id,
                observation_id=observation_id,
                content=observation.body,
                selected_by=tuple(
                    operator for operator in _operator_order() if operator in operators
                ),
                artifact_digest=artifact_digest,
            )
        )
    return tuple(selected), tuple(source_claims), tuple(conflicts), tuple(deltas)


def _has_temporal_candidates(
    retrieval: RetrievalResult | None, traversal: TraversalResult | None
) -> bool:
    return bool(
        (retrieval is not None and retrieval.hits) or (traversal is not None and traversal.claims)
    )


def _compile_answer(
    execution_id: str,
    query: Query,
    selected: tuple[SelectedEvidence, ...],
    source_claims: tuple[dict[str, Any], ...],
    conflicts: tuple[ActiveConflict, ...],
    policy: ReasonPolicy,
    *,
    deltas: tuple[LifecycleDelta, ...] = (),
    temporal_candidates: bool = False,
) -> AnswerEnvelope:
    answer, _ = _compile_answer_with_basis(
        execution_id,
        query,
        selected,
        source_claims,
        conflicts,
        deltas,
        temporal_candidates,
        policy,
    )
    return answer


def _compile_answer_with_basis(
    execution_id: str,
    query: Query,
    selected: tuple[SelectedEvidence, ...],
    source_claims: tuple[dict[str, Any], ...],
    conflicts: tuple[ActiveConflict, ...],
    deltas: tuple[LifecycleDelta, ...],
    temporal_candidates: bool,
    policy: ReasonPolicy,
) -> tuple[AnswerEnvelope, AnswerBasis | None]:
    answer_id = f"ans_{execution_id.removeprefix('exec_')}"
    compiled_at = query.as_of or "1970-01-01T00:00:00Z"
    evidence_by_ref = {(item.event_id, item.observation_id): item for item in selected}
    source_claim_ids = tuple(sorted(cast(str, claim["claim_id"]) for claim in source_claims))

    def basis(
        outcome_code: OutcomeCode,
        resolutions: tuple[LifecycleResolution, ...] = (),
    ) -> AnswerBasis | None:
        if not policy.is_v2:
            return None
        return AnswerBasis(outcome_code, source_claim_ids, resolutions)

    if conflicts:
        citations = _claim_citations(source_claims, evidence_by_ref)
        reason = "The selected evidence contains unresolved active contradictions."
        return (
            _non_answer(answer_id, query, "abstained", reason, citations, compiled_at),
            basis("abstained_active_conflict"),
        )
    if not source_claims:
        if policy.is_v2 and query.query_class == "temporal_state" and temporal_candidates:
            reason = "The snapshot has no evidence for the requested date."
            return (
                _non_answer(answer_id, query, "abstained", reason, (), compiled_at),
                basis("abstained_temporal_absence"),
            )
        if not selected:
            reason = "No qualifying evidence was found."
            return (
                _non_answer(answer_id, query, "no_evidence", reason, (), compiled_at),
                basis("no_evidence"),
            )
        reason = "Selected evidence contains no supported structured claim."
        citations = tuple(
            (item.event_id, item.observation_id, item.artifact_digest) for item in selected
        )
        return (
            _non_answer(answer_id, query, "abstained", reason, citations, compiled_at),
            basis("abstained_no_structured_claim"),
        )

    confidences = tuple(float(claim["confidence"]) for claim in source_claims)
    threshold = query.minimum_confidence
    if threshold is not None and min(confidences) < threshold:
        reason = "Selected structured claim support is below the query minimum confidence."
        return (
            _non_answer(
                answer_id,
                query,
                "abstained",
                reason,
                _claim_citations(source_claims, evidence_by_ref),
                compiled_at,
            ),
            basis("abstained_low_confidence"),
        )
    propositions: dict[tuple[str, str], set[str]] = {}
    rendered: list[tuple[str, str]] = []
    try:
        for claim in source_claims:
            subject = cast(str, claim["subject_entity_id"])
            predicate = cast(str, claim["predicate"])
            object_text = _claim_object_text(cast(dict[str, Any], claim["object"]))
            propositions.setdefault((subject, predicate), set()).add(object_text)
            rendered.append(
                (cast(str, claim["claim_id"]), _claim_sentence(subject, predicate, object_text))
            )
    except ReasoningValidationError:
        reason = "Selected structured claims use an unsupported answer template."
        return (
            _non_answer(
                answer_id,
                query,
                "abstained",
                reason,
                _claim_citations(source_claims, evidence_by_ref),
                compiled_at,
            ),
            basis("abstained_unsupported_claim_template"),
        )
    rendered = sorted(set(rendered))
    rendered_by_id = dict(rendered)
    resolutions = (
        _lifecycle_resolutions(source_claims, deltas)
        if policy.is_v2 and query.query_class == "contradiction_supersession"
        else ()
    )
    if resolutions:
        if len(resolutions) != 1 or len(rendered) != 2:
            reason = "The fixed query-class policy cannot compile multiple lifecycle resolutions."
            return (
                _non_answer(
                    answer_id,
                    query,
                    "abstained",
                    reason,
                    _claim_citations(source_claims, evidence_by_ref),
                    compiled_at,
                ),
                basis("abstained_query_multiplicity", resolutions),
            )
        resolution = resolutions[0]
        prior = rendered_by_id[resolution.prior_claim_id]
        replacement = rendered_by_id[resolution.replacement_claim_id]
        prefix = f"At {query.as_of}, " if query.as_of is not None else ""
        text = f"{prefix}{replacement} Superseded prior claim: {prior}"
        outcome_code: OutcomeCode = "answered_supersession"
    elif any(len(objects) > 1 for objects in propositions.values()):
        reason = "Selected structured claims contain unresolved incompatible values."
        return (
            _non_answer(
                answer_id,
                query,
                "abstained",
                reason,
                _claim_citations(source_claims, evidence_by_ref),
                compiled_at,
            ),
            basis("abstained_incompatible_claims"),
        )
    elif query.query_class != "capability_synthesis" and len(rendered) != 1:
        reason = "The fixed query-class policy cannot compile multiple structured claims."
        return (
            _non_answer(
                answer_id,
                query,
                "abstained",
                reason,
                _claim_citations(source_claims, evidence_by_ref),
                compiled_at,
            ),
            basis("abstained_query_multiplicity"),
        )
    else:
        text = "\n".join(sentence for _, sentence in rendered)
        if policy.is_v2 and query.query_class == "temporal_state":
            text = f"At {query.as_of}, {text}"
            outcome_code = "answered_temporal_claims"
        else:
            outcome_code = "answered_claims"
    if not 1 <= len(text) <= policy.max_answer_characters:
        raise ReasoningResourceLimitError(
            f"compiled answer exceeds {policy.max_answer_characters} characters"
        )
    citations = _claim_citations(source_claims, evidence_by_ref)
    if not citations:
        raise ReasoningValidationError("answered result has no selected claim citations")
    return (
        AnswerEnvelope(
            answer_id=answer_id,
            query_id=query.query_id,
            status="answered",
            text=text,
            confidence=min(confidences),
            citations=citations,
            derived_claim_ids=tuple(claim_id for claim_id, _ in rendered),
            compiled_at=compiled_at,
        ),
        basis(outcome_code, resolutions),
    )


def _lifecycle_resolutions(
    source_claims: tuple[dict[str, Any], ...],
    deltas: tuple[LifecycleDelta, ...],
) -> tuple[LifecycleResolution, ...]:
    claims = {cast(str, claim["claim_id"]): claim for claim in source_claims}
    resolutions: list[LifecycleResolution] = []
    for delta in deltas:
        replacement_id = delta.replacement_claim_id
        if (
            delta.status != "superseded"
            or replacement_id is None
            or delta.claim_id not in claims
            or replacement_id not in claims
        ):
            continue
        references = set(delta.evidence_refs)
        for claim_id in (delta.claim_id, replacement_id):
            claim = claims[claim_id]
            for value in _array(claim["evidence_refs"], "claim.evidence_refs"):
                reference = _object(value, "claim.evidence_refs[]")
                references.add(
                    (
                        cast(str, reference["event_id"]),
                        cast(str, reference["observation_id"]),
                    )
                )
        resolutions.append(
            LifecycleResolution(
                prior_claim_id=delta.claim_id,
                replacement_claim_id=replacement_id,
                effective_at=delta.effective_at,
                evidence_refs=tuple(sorted(references)),
            )
        )
    ordered = tuple(sorted(set(resolutions)))
    if len(ordered) > MAX_LIFECYCLE_DELTAS:
        raise ReasoningResourceLimitError(
            f"reasoning produced more than {MAX_LIFECYCLE_DELTAS} lifecycle resolutions"
        )
    return ordered


def _non_answer(
    answer_id: str,
    query: Query,
    status: Literal["abstained", "no_evidence"],
    reason: str,
    citations: tuple[tuple[str, str, str | None], ...],
    compiled_at: str,
) -> AnswerEnvelope:
    if status == "no_evidence":
        citations = ()
    return AnswerEnvelope(
        answer_id=answer_id,
        query_id=query.query_id,
        status=status,
        text=reason,
        confidence=0.0,
        citations=citations,
        derived_claim_ids=(),
        compiled_at=compiled_at,
        abstention_reason=reason,
    )


def _claim_citations(
    claims: Sequence[Mapping[str, object]],
    evidence_by_ref: Mapping[tuple[str, str], SelectedEvidence],
) -> tuple[tuple[str, str, str | None], ...]:
    citations: set[tuple[str, str, str | None]] = set()
    for claim in claims:
        for value in _array(claim["evidence_refs"], "claim.evidence_refs"):
            reference = _object(value, "claim.evidence_refs[]")
            key = (cast(str, reference["event_id"]), cast(str, reference["observation_id"]))
            evidence = evidence_by_ref.get(key)
            if evidence is None:
                raise ReasoningValidationError(
                    f"claim citation is outside selected evidence: {key[0]}/{key[1]}"
                )
            citations.add((key[0], key[1], evidence.artifact_digest))
    return tuple(sorted(citations, key=lambda value: (value[0], value[1], value[2] or "")))


def _claim_object_text(value: dict[str, Any]) -> str:
    if set(value) == {"entity_id"}:
        return _pattern(value["entity_id"], _ENTITY_ID, "claim.object.entity_id")
    if set(value) != {"value"}:
        raise ReasoningValidationError("claim object is not supported by the answer template")
    item = value["value"]
    if isinstance(item, bool):
        return "true" if item else "false"
    if item is None:
        return "null"
    if isinstance(item, str):
        if not item or len(item) > 2_000 or any(character in "\r\n" for character in item):
            raise ReasoningValidationError("claim string value is not a bounded single line")
        return item
    if isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(float(item)):
        return canonical_json(item)
    raise ReasoningValidationError("claim value requires a scalar answer template")


def _claim_sentence(subject: str, predicate: str, object_text: str) -> str:
    phrase = predicate.replace(".", " ").replace("_", " ").replace("-", " ")
    sentence = f"{subject} {phrase} {object_text}"
    return sentence if sentence.endswith((".", "!", "?")) else f"{sentence}."


def _context_record(selected: tuple[SelectedEvidence, ...], policy: ReasonPolicy) -> ContextRecord:
    context_bytes = canonical_json([item.as_dict() for item in selected]).encode("utf-8")
    if len(context_bytes) > policy.max_context_bytes:
        raise ReasoningResourceLimitError(
            f"reasoning context exceeds {policy.max_context_bytes} UTF-8 bytes"
        )
    references = tuple(
        (item.event_id, item.observation_id, item.artifact_digest) for item in selected
    )
    return ContextRecord(
        evidence_refs=references,
        byte_size=len(context_bytes),
        content_digest=f"sha256:{hashlib.sha256(context_bytes).hexdigest()}",
    )


def _execution_id(
    request: ReasonRequest,
    plan: ReasonPlan,
    retrieval_json: str | None,
    traversal_json: str | None,
    index_fingerprint: str | None,
    graph_fingerprint: str | None,
) -> str:
    identity = {
        "schema_version": "praxisledger.reason-execution-identity/v1",
        "request": request.as_dict(),
        "plan": plan.as_dict(),
        "index_fingerprint": index_fingerprint,
        "graph_fingerprint": graph_fingerprint,
        "retrieval_result": None if retrieval_json is None else json.loads(retrieval_json),
        "traversal_result": None if traversal_json is None else json.loads(traversal_json),
    }
    digest = hashlib.sha256(canonical_json(identity).encode("utf-8")).hexdigest()
    return f"exec_{digest[:32]}"


def _parse_plan(value: object, request: ReasonRequest, policy: ReasonPolicy) -> ReasonPlan:
    root = _object(value, "result.plan")
    expected = build_reason_plan(request, policy)
    if root != expected.as_dict():
        raise ReasoningReplayMismatchError("stored plan is not the declared query-class plan")
    return expected


def _parse_selected_evidence(
    value: object, plan: ReasonPlan | None = None
) -> tuple[SelectedEvidence, ...]:
    values = _array(value, "result.selected_evidence")
    if len(values) > MAX_SELECTED_EVIDENCE:
        raise ReasoningResourceLimitError(
            f"result.selected_evidence has more than {MAX_SELECTED_EVIDENCE} values"
        )
    selected: list[SelectedEvidence] = []
    for index, raw in enumerate(values):
        path = f"result.selected_evidence[{index}]"
        item = _object(raw, path)
        _keys(
            item,
            required={"event_id", "observation_id", "content", "selected_by"},
            optional={"artifact_digest"},
            path=path,
        )
        operators_value = _array(item["selected_by"], f"{path}.selected_by")
        if not operators_value or any(value not in _operator_order() for value in operators_value):
            raise ReasoningReplayMismatchError(f"{path}.selected_by is invalid")
        operators = tuple(cast(OperatorName, value) for value in operators_value)
        if len(set(operators)) != len(operators):
            raise ReasoningReplayMismatchError(f"{path}.selected_by must be unique")
        canonical_operators = tuple(
            operator for operator in _operator_order() if operator in operators
        )
        if operators != canonical_operators:
            raise ReasoningReplayMismatchError(f"{path}.selected_by is not canonical")
        if plan is not None and any(operator not in plan.operators for operator in operators):
            raise ReasoningReplayMismatchError(f"{path}.selected_by is outside the fixed plan")
        selected.append(
            SelectedEvidence(
                event_id=_pattern(item["event_id"], _EVENT_ID, f"{path}.event_id"),
                observation_id=_pattern(
                    item["observation_id"], _OBSERVATION_ID, f"{path}.observation_id"
                ),
                content=_bounded_string(item["content"], 262_144, f"{path}.content"),
                selected_by=operators,
                artifact_digest=(
                    None
                    if "artifact_digest" not in item
                    else _pattern(item["artifact_digest"], _DIGEST, f"{path}.artifact_digest")
                ),
            )
        )
    ordered = tuple(sorted(selected))
    if tuple(selected) != ordered or len(set(selected)) != len(selected):
        raise ReasoningReplayMismatchError("selected evidence must be sorted and unique")
    return ordered


def _parse_source_claims(value: object) -> tuple[dict[str, Any], ...]:
    values = _array(value, "result.source_claims")
    if len(values) > MAX_SOURCE_CLAIMS:
        raise ReasoningResourceLimitError(
            f"result.source_claims has more than {MAX_SOURCE_CLAIMS} values"
        )
    claims = tuple(
        _validate_claim_document(_object(item, "result.source_claims[]")) for item in values
    )
    ordered = tuple(sorted(claims, key=lambda item: cast(str, item["claim_id"])))
    if claims != ordered or len({claim["claim_id"] for claim in claims}) != len(claims):
        raise ReasoningReplayMismatchError("source claims must be sorted and unique")
    return claims


def _validate_claim_document(value: Mapping[str, object]) -> dict[str, Any]:
    root = _normalized_document(value, "source claim")
    _keys(
        root,
        required={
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
        optional={"supersedes_claim_ids"},
        path="source claim",
    )
    if root["schema_version"] != "praxisledger.claim/v1":
        raise ReasoningValidationError("source claim has an unsupported schema_version")
    _pattern(root["claim_id"], _CLAIM_ID, "source claim.claim_id")
    _pattern(root["subject_entity_id"], _ENTITY_ID, "source claim.subject_entity_id")
    _pattern(root["predicate"], _TYPE_NAME, "source claim.predicate")
    object_value = _object(root["object"], "source claim.object")
    if set(object_value) not in ({"entity_id"}, {"value"}):
        raise ReasoningValidationError("source claim.object is invalid")
    if "entity_id" in object_value:
        _pattern(object_value["entity_id"], _ENTITY_ID, "source claim.object.entity_id")
    try:
        start = parse_timestamp(root["valid_from"], "source claim.valid_from")[1]
        end = (
            None
            if root["valid_until"] is None
            else parse_timestamp(root["valid_until"], "source claim.valid_until")[1]
        )
        derived = parse_timestamp(root["derived_at"], "source claim.derived_at")[1]
    except GraphValidationError as error:
        raise ReasoningValidationError(str(error)) from error
    if end is not None and end <= start:
        raise ReasoningValidationError("source claim.valid_until must be later than valid_from")
    if derived < start:
        raise ReasoningValidationError("source claim.derived_at cannot precede valid_from")
    confidence = root["confidence"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ReasoningValidationError("source claim.confidence must be a number")
    if not math.isfinite(float(confidence)) or not 0 <= float(confidence) <= 1:
        raise ReasoningValidationError("source claim.confidence must be between 0 and 1")
    if root["status"] not in {"accepted", "candidate"}:
        raise ReasoningValidationError("source claim must be active accepted or candidate state")
    references = _array(root["evidence_refs"], "source claim.evidence_refs")
    if not references or len(references) > 256:
        raise ReasoningValidationError("source claim.evidence_refs must contain 1 to 256 values")
    normalized_refs: list[tuple[str, str]] = []
    for index, reference in enumerate(references):
        item = _object(reference, f"source claim.evidence_refs[{index}]")
        _keys(
            item,
            required={"event_id", "observation_id"},
            optional=set(),
            path=f"source claim.evidence_refs[{index}]",
        )
        normalized_refs.append(
            (
                _pattern(item["event_id"], _EVENT_ID, "source claim evidence event"),
                _pattern(
                    item["observation_id"], _OBSERVATION_ID, "source claim evidence observation"
                ),
            )
        )
    if len(set(normalized_refs)) != len(normalized_refs):
        raise ReasoningValidationError("source claim.evidence_refs must be unique")
    supersedes = _array(root.get("supersedes_claim_ids", []), "source claim.supersedes_claim_ids")
    normalized_supersedes = tuple(
        _pattern(item, _CLAIM_ID, "source claim.supersedes_claim_ids[]") for item in supersedes
    )
    if len(set(normalized_supersedes)) != len(normalized_supersedes):
        raise ReasoningValidationError("source claim.supersedes_claim_ids must be unique")
    root["confidence"] = float(confidence)
    root["evidence_refs"] = [
        {"event_id": event_id, "observation_id": observation_id}
        for event_id, observation_id in sorted(normalized_refs)
    ]
    root["supersedes_claim_ids"] = sorted(normalized_supersedes)
    return root


def _parse_conflicts(value: object) -> tuple[ActiveConflict, ...]:
    values = _array(value, "result.active_conflicts")
    if len(values) > MAX_ACTIVE_CONFLICTS:
        raise ReasoningResourceLimitError("stored active conflict limit is exceeded")
    conflicts: list[ActiveConflict] = []
    for raw in values:
        item = _object(raw, "result.active_conflicts[]")
        _keys(
            item,
            required={"left_claim_id", "right_claim_id", "effective_at", "evidence_refs"},
            optional=set(),
            path="result.active_conflicts[]",
        )
        references = _parse_reference_pairs(item["evidence_refs"], "conflict.evidence_refs")
        effective_at = _timestamp_text(item["effective_at"], "conflict.effective_at")
        conflicts.append(
            ActiveConflict(
                _pattern(item["left_claim_id"], _CLAIM_ID, "conflict.left_claim_id"),
                _pattern(item["right_claim_id"], _CLAIM_ID, "conflict.right_claim_id"),
                effective_at,
                references,
            )
        )
    ordered = tuple(sorted(conflicts))
    if tuple(conflicts) != ordered or len(set(conflicts)) != len(conflicts):
        raise ReasoningReplayMismatchError("active conflicts must be sorted and unique")
    return ordered


def _parse_deltas(value: object) -> tuple[LifecycleDelta, ...]:
    values = _array(value, "result.lifecycle_deltas")
    if len(values) > MAX_LIFECYCLE_DELTAS:
        raise ReasoningResourceLimitError("stored lifecycle delta limit is exceeded")
    deltas: list[LifecycleDelta] = []
    for raw in values:
        item = _object(raw, "result.lifecycle_deltas[]")
        _keys(
            item,
            required={"claim_id", "status", "effective_at", "evidence_refs"},
            optional={"replacement_claim_id"},
            path="result.lifecycle_deltas[]",
        )
        status = item["status"]
        if status not in {"retracted", "superseded"}:
            raise ReasoningReplayMismatchError("stored lifecycle status is invalid")
        replacement = item.get("replacement_claim_id")
        deltas.append(
            LifecycleDelta(
                claim_id=_pattern(item["claim_id"], _CLAIM_ID, "delta.claim_id"),
                status=cast(Literal["retracted", "superseded"], status),
                effective_at=_timestamp_text(item["effective_at"], "delta.effective_at"),
                replacement_claim_id=(
                    None
                    if replacement is None
                    else _pattern(replacement, _CLAIM_ID, "delta.replacement_claim_id")
                ),
                evidence_refs=_parse_reference_pairs(item["evidence_refs"], "delta.evidence_refs"),
            )
        )
    ordered = tuple(sorted(deltas))
    if tuple(deltas) != ordered or len(set(deltas)) != len(deltas):
        raise ReasoningReplayMismatchError("lifecycle deltas must be sorted and unique")
    return ordered


def _parse_answer_basis(
    value: object,
    source_claims: tuple[dict[str, Any], ...],
    deltas: tuple[LifecycleDelta, ...],
) -> AnswerBasis:
    root = _object(value, "result.answer_basis")
    _keys(
        root,
        required={"outcome_code", "source_claim_ids", "lifecycle_resolutions"},
        optional=set(),
        path="result.answer_basis",
    )
    outcome = root["outcome_code"]
    if outcome not in _OUTCOME_CODES:
        raise ReasoningReplayMismatchError("stored answer outcome code is invalid")
    claim_values = _array(root["source_claim_ids"], "result.answer_basis.source_claim_ids")
    if len(claim_values) > MAX_SOURCE_CLAIMS:
        raise ReasoningResourceLimitError("stored answer basis source-claim limit is exceeded")
    claim_ids = tuple(
        _pattern(item, _CLAIM_ID, "result.answer_basis.source_claim_ids[]") for item in claim_values
    )
    expected_claim_ids = tuple(sorted(cast(str, claim["claim_id"]) for claim in source_claims))
    if claim_ids != expected_claim_ids:
        raise ReasoningReplayMismatchError("stored answer basis source claims differ")
    resolution_values = _array(
        root["lifecycle_resolutions"], "result.answer_basis.lifecycle_resolutions"
    )
    if len(resolution_values) > MAX_LIFECYCLE_DELTAS:
        raise ReasoningResourceLimitError("stored answer basis lifecycle limit is exceeded")
    resolutions: list[LifecycleResolution] = []
    for raw in resolution_values:
        item = _object(raw, "result.answer_basis.lifecycle_resolutions[]")
        _keys(
            item,
            required={
                "prior_claim_id",
                "replacement_claim_id",
                "effective_at",
                "evidence_refs",
            },
            optional=set(),
            path="result.answer_basis.lifecycle_resolutions[]",
        )
        resolutions.append(
            LifecycleResolution(
                prior_claim_id=_pattern(
                    item["prior_claim_id"], _CLAIM_ID, "answer basis prior claim"
                ),
                replacement_claim_id=_pattern(
                    item["replacement_claim_id"],
                    _CLAIM_ID,
                    "answer basis replacement claim",
                ),
                effective_at=_timestamp_text(item["effective_at"], "answer basis effective_at"),
                evidence_refs=_parse_reference_pairs(
                    item["evidence_refs"], "answer basis evidence_refs"
                ),
            )
        )
    ordered = tuple(sorted(set(resolutions)))
    if tuple(resolutions) != ordered:
        raise ReasoningReplayMismatchError(
            "stored answer basis lifecycle resolutions must be sorted and unique"
        )
    expected_resolutions = _lifecycle_resolutions(source_claims, deltas)
    if ordered not in {(), expected_resolutions}:
        raise ReasoningReplayMismatchError("stored answer lifecycle basis is not derived")
    return AnswerBasis(cast(OutcomeCode, outcome), claim_ids, ordered)


def _stored_temporal_candidates(
    retrieval: Mapping[str, object] | None,
    traversal: Mapping[str, object] | None,
) -> bool:
    return bool(
        (retrieval is not None and _array(retrieval["hits"], "stored retrieval hits"))
        or (traversal is not None and _array(traversal["claims"], "stored traversal claims"))
    )


def _parse_answer(value: object) -> AnswerEnvelope:
    root = _object(value, "result.answer")
    required = {
        "schema_version",
        "answer_id",
        "query_id",
        "status",
        "text",
        "confidence",
        "citations",
        "derived_claim_ids",
        "compiled_at",
    }
    _keys(root, required=required, optional={"abstention_reason"}, path="result.answer")
    if root["schema_version"] != "praxisledger.answer/v1":
        raise ReasoningReplayMismatchError("stored answer schema is unsupported")
    status = root["status"]
    if status not in {"answered", "abstained", "no_evidence"}:
        raise ReasoningReplayMismatchError("stored answer status is invalid")
    confidence = root["confidence"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ReasoningReplayMismatchError("stored answer confidence is invalid")
    citation_values = _array(root["citations"], "result.answer.citations")
    citations: list[tuple[str, str, str | None]] = []
    for raw in citation_values:
        item = _object(raw, "result.answer.citations[]")
        _keys(
            item,
            required={"event_id", "observation_id"},
            optional={"artifact_digest"},
            path="result.answer.citations[]",
        )
        citations.append(
            (
                _pattern(item["event_id"], _EVENT_ID, "answer citation event"),
                _pattern(item["observation_id"], _OBSERVATION_ID, "answer citation observation"),
                (
                    None
                    if "artifact_digest" not in item
                    else _pattern(item["artifact_digest"], _DIGEST, "answer citation artifact")
                ),
            )
        )
    claim_ids = tuple(
        _pattern(item, _CLAIM_ID, "answer.derived_claim_ids[]")
        for item in _array(root["derived_claim_ids"], "answer.derived_claim_ids")
    )
    reason_value = root.get("abstention_reason")
    reason = (
        None
        if reason_value is None
        else _bounded_string(reason_value, 2_000, "answer.abstention_reason")
    )
    return AnswerEnvelope(
        answer_id=_pattern(root["answer_id"], _ANSWER_ID, "answer.answer_id"),
        query_id=_pattern(root["query_id"], _QUERY_ID, "answer.query_id"),
        status=cast(AnswerStatus, status),
        text=_bounded_string(root["text"], MAX_ANSWER_CHARACTERS, "answer.text"),
        confidence=float(confidence),
        citations=tuple(citations),
        derived_claim_ids=claim_ids,
        compiled_at=_timestamp_text(root["compiled_at"], "answer.compiled_at"),
        abstention_reason=reason,
    )


def _parse_reference_pairs(value: object, path: str) -> tuple[tuple[str, str], ...]:
    values = _array(value, path)
    if not values:
        raise ReasoningReplayMismatchError(f"{path} must contain at least one value")
    if len(values) > 256:
        raise ReasoningResourceLimitError(f"{path} must contain 1 to 256 values")
    references: list[tuple[str, str]] = []
    for raw in values:
        item = _object(raw, f"{path}[]")
        _keys(
            item,
            required={"event_id", "observation_id"},
            optional=set(),
            path=f"{path}[]",
        )
        references.append(
            (
                _pattern(item["event_id"], _EVENT_ID, f"{path}.event_id"),
                _pattern(item["observation_id"], _OBSERVATION_ID, f"{path}.observation_id"),
            )
        )
    ordered = tuple(sorted(references))
    if tuple(references) != ordered or len(set(references)) != len(references):
        raise ReasoningReplayMismatchError(f"{path} must be sorted and unique")
    return ordered


def _bounded_live_reference_pairs(
    references: tuple[tuple[str, str], ...], path: str
) -> tuple[tuple[str, str], ...]:
    if not references:
        raise ReasoningValidationError(f"{path} must contain at least one value")
    if len(references) > 256:
        raise ReasoningResourceLimitError(f"{path} must contain 1 to 256 values")
    ordered = tuple(sorted(references))
    if len(set(ordered)) != len(ordered):
        raise ReasoningValidationError(f"{path} must be unique")
    for event_id, observation_id in ordered:
        _pattern(event_id, _EVENT_ID, f"{path}.event_id")
        _pattern(observation_id, _OBSERVATION_ID, f"{path}.observation_id")
    return ordered


def _operator_order() -> tuple[OperatorName, ...]:
    result: list[OperatorName] = []
    for query_class in _QUERY_CLASSES:
        for operator in _PLANS[query_class]:
            if operator not in result:
                result.append(operator)
    return tuple(result)


def _observation_reference(value: str) -> tuple[str, str] | None:
    parts = value.split(":")
    if len(parts) != 3 or parts[0] != "observation":
        return None
    if _EVENT_ID.fullmatch(parts[1]) is None or _OBSERVATION_ID.fullmatch(parts[2]) is None:
        raise ReasoningValidationError(f"retrieval citation is malformed: {value}")
    return parts[1], parts[2]


def _event_is_visible(event: EvidenceEventRecord, as_of: str | None) -> bool:
    if as_of is None:
        return True
    try:
        return (
            parse_timestamp(event.observed_at, "event.observed_at")[1]
            <= parse_timestamp(as_of, "query.as_of")[1]
        )
    except GraphValidationError as error:
        raise ReasoningValidationError(str(error)) from error


def _at_or_before(value: str, boundary: str) -> bool:
    try:
        return parse_timestamp(value, "effective_at")[1] <= parse_timestamp(boundary, "as_of")[1]
    except GraphValidationError as error:
        raise ReasoningValidationError(str(error)) from error


def _timestamp_text(value: object, path: str) -> str:
    try:
        return parse_timestamp(value, path)[0]
    except GraphValidationError as error:
        raise ReasoningReplayMismatchError(str(error)) from error


def _optional_digest(value: object, path: str) -> str | None:
    return None if value is None else _pattern(value, _DIGEST, path)


def _optional_operator_document(value: object, path: str) -> dict[str, Any] | None:
    if value is None:
        return None
    return _object(value, f"result.operator_results.{path}")


def _validate_retrieval_operator_result(
    value: Mapping[str, object], request: ReasonRequest
) -> None:
    path = "result.operator_results.retrieval"
    root = _object(value, path)
    _keys(
        root,
        required={
            "schema_version",
            "ok",
            "request_id",
            "ledger_revision",
            "hits",
            "result_fingerprint",
        },
        optional=set(),
        path=path,
    )
    if root["schema_version"] != "praxisledger.retrieval_result/v1" or root["ok"] is not True:
        raise ReasoningValidationError("stored retrieval result is not a successful v1 result")
    declared = request.retrieval_request
    if declared is None:
        raise ReasoningValidationError("stored retrieval result has no declared request")
    request_id = _pattern(root["request_id"], _RETRIEVAL_REQUEST_ID, f"{path}.request_id")
    if request_id != declared.request_id:
        raise ReasoningValidationError("stored retrieval result request identity differs")
    revision = _pattern(root["ledger_revision"], _DIGEST, f"{path}.ledger_revision")
    if revision != request.ledger_revision:
        raise ReasoningValidationError("stored retrieval result revision differs")
    hits = _array(root["hits"], f"{path}.hits")
    if len(hits) > 100:
        raise ReasoningResourceLimitError("stored retrieval result has more than 100 hits")
    ranks: list[int] = []
    for index, raw in enumerate(hits):
        ranks.append(_validate_retrieval_hit(raw, index))
    if ranks != list(range(1, len(ranks) + 1)):
        raise ReasoningValidationError("stored retrieval result ranks are not contiguous")
    _validate_nested_result_fingerprint(root, path)


def _validate_retrieval_hit(value: object, index: int) -> int:
    path = f"result.operator_results.retrieval.hits[{index}]"
    item = _object(value, path)
    _keys(
        item,
        required={
            "rank",
            "source_ref",
            "source",
            "chunk_ordinal",
            "content",
            "citations",
            "stages",
            "signals",
            "source_metadata",
        },
        optional=set(),
        path=path,
    )
    rank = _integer(item["rank"], 1, 100, f"{path}.rank")
    _bounded_string(item["source_ref"], 512, f"{path}.source_ref")
    source = _object(item["source"], f"{path}.source")
    kind = source.get("kind")
    if kind not in {"artifact", "event", "observation", "entity", "edge", "claim"}:
        raise ReasoningValidationError(f"{path}.source.kind is invalid")
    expected_source_keys = {"kind", "id", "event_id"} if kind == "observation" else {"kind", "id"}
    _keys(source, required=expected_source_keys, optional=set(), path=f"{path}.source")
    _bounded_string(source["id"], 135, f"{path}.source.id")
    if kind == "observation":
        _pattern(source["event_id"], _EVENT_ID, f"{path}.source.event_id")
    ordinal = item["chunk_ordinal"]
    if ordinal is not None and (type(ordinal) is not int or ordinal < 0):
        raise ReasoningValidationError(f"{path}.chunk_ordinal is invalid")
    _bounded_string(item["content"], 1_048_576, f"{path}.content")
    citations = _array(item["citations"], f"{path}.citations")
    if not 1 <= len(citations) <= 256:
        raise ReasoningResourceLimitError(f"{path}.citations must contain 1 to 256 values")
    normalized_citations = tuple(
        _bounded_string(citation, 512, f"{path}.citations[]") for citation in citations
    )
    if len(set(normalized_citations)) != len(normalized_citations):
        raise ReasoningValidationError(f"{path}.citations must be unique")
    stages = _array(item["stages"], f"{path}.stages")
    if not 1 <= len(stages) <= 2 or any(stage not in {"exact", "lexical"} for stage in stages):
        raise ReasoningValidationError(f"{path}.stages is invalid")
    if len(set(cast(Sequence[object], stages))) != len(stages):
        raise ReasoningValidationError(f"{path}.stages must be unique")
    signals = _object(item["signals"], f"{path}.signals")
    if not signals or set(signals) - {"exact_match", "fts5_bm25"}:
        raise ReasoningValidationError(f"{path}.signals is invalid")
    for name, signal in signals.items():
        if isinstance(signal, bool) or not isinstance(signal, (int, float)):
            raise ReasoningValidationError(f"{path}.signals.{name} must be a number")
        if not math.isfinite(float(signal)):
            raise ReasoningValidationError(f"{path}.signals.{name} must be finite")
        if name == "exact_match" and not 0 <= float(signal) <= 1:
            raise ReasoningValidationError(f"{path}.signals.exact_match is invalid")
    metadata = _object(item["source_metadata"], f"{path}.source_metadata")
    if set(metadata) - {"media_type", "event_type", "observation_kind"}:
        raise ReasoningValidationError(f"{path}.source_metadata fields are invalid")
    for name, metadata_value in metadata.items():
        maximum = 256 if name == "media_type" else 128
        _bounded_string(metadata_value, maximum, f"{path}.source_metadata.{name}")
    return rank


def _validate_traversal_operator_result(
    value: Mapping[str, object],
    request: ReasonRequest,
    graph_fingerprint: str,
    policy: ReasonPolicy | None = None,
) -> None:
    path = "result.operator_results.traversal"
    root = _object(value, path)
    _keys(
        root,
        required={
            "schema_version",
            "ok",
            "request_id",
            "ledger_revision",
            "graph_fingerprint",
            "as_of",
            "entities",
            "edges",
            "claims",
            "conflicts",
            "result_fingerprint",
        },
        optional=set(),
        path=path,
    )
    if root["schema_version"] != "praxisledger.traversal_result/v1" or root["ok"] is not True:
        raise ReasoningValidationError("stored traversal result is not a successful v1 result")
    expected_request = traversal_request_document(
        request, graph_fingerprint, _validated_reason_policy(policy)
    )
    request_id = _pattern(root["request_id"], _TRAVERSAL_REQUEST_ID, f"{path}.request_id")
    if request_id != expected_request["request_id"]:
        raise ReasoningValidationError("stored traversal result request identity differs")
    revision = _pattern(root["ledger_revision"], _DIGEST, f"{path}.ledger_revision")
    if revision != request.ledger_revision:
        raise ReasoningValidationError("stored traversal result revision differs")
    stored_graph = _pattern(root["graph_fingerprint"], _DIGEST, f"{path}.graph_fingerprint")
    if stored_graph != graph_fingerprint:
        raise ReasoningValidationError("stored traversal result graph identity differs")
    as_of = _timestamp_text(root["as_of"], f"{path}.as_of")
    if as_of != request.query.as_of:
        raise ReasoningValidationError("stored traversal result as_of differs")

    entities = _array(root["entities"], f"{path}.entities")
    edges = _array(root["edges"], f"{path}.edges")
    claims = _array(root["claims"], f"{path}.claims")
    conflicts = _array(root["conflicts"], f"{path}.conflicts")
    for values, maximum, name in (
        (entities, 1_000, "entities"),
        (edges, 5_000, "edges"),
        (claims, 1_000, "claims"),
        (conflicts, 5_000, "conflicts"),
    ):
        if len(values) > maximum:
            raise ReasoningResourceLimitError(
                f"stored traversal result has more than {maximum} {name}"
            )

    entity_ids = {_validate_traversed_entity(item, index) for index, item in enumerate(entities)}
    if len(entity_ids) != len(entities):
        raise ReasoningValidationError("stored traversal entities must be unique")
    edge_ids = {_validate_traversed_edge(item, index) for index, item in enumerate(edges)}
    if len(edge_ids) != len(edges):
        raise ReasoningValidationError("stored traversal edges must be unique")
    claim_links = [_validate_traversed_claim(item, index) for index, item in enumerate(claims)]
    claim_ids = {claim_id for claim_id, _ in claim_links}
    if len(claim_ids) != len(claims):
        raise ReasoningValidationError("stored traversal claims must be unique")
    conflict_pairs = {
        _validate_traversal_conflict(item, index) for index, item in enumerate(conflicts)
    }
    if len(conflict_pairs) != len(conflicts):
        raise ReasoningValidationError("stored traversal conflicts must be unique")
    if any(left not in claim_ids or right not in claim_ids for left, right in conflict_pairs):
        raise ReasoningValidationError("stored traversal conflict refers to an absent claim")
    for claim_id, contradicted_by in claim_links:
        for other_id in contradicted_by:
            pair = tuple(sorted((claim_id, other_id)))
            if cast(tuple[str, str], pair) not in conflict_pairs:
                raise ReasoningValidationError(
                    "stored traversal claim conflict links do not match conflicts"
                )
    _validate_nested_result_fingerprint(root, path)


def _validate_traversed_entity(value: object, index: int) -> str:
    path = f"result.operator_results.traversal.entities[{index}]"
    item = _object(value, path)
    _keys(item, required={"depth", "document"}, optional=set(), path=path)
    _integer(item["depth"], 0, 4, f"{path}.depth")
    document = _object(item["document"], f"{path}.document")
    _keys(
        document,
        required={
            "schema_version",
            "entity_id",
            "entity_type",
            "name",
            "first_observed_at",
            "evidence_refs",
        },
        optional={"aliases", "attributes"},
        path=f"{path}.document",
    )
    if document["schema_version"] != "praxisledger.entity/v1":
        raise ReasoningValidationError(f"{path}.document schema is invalid")
    entity_id = _pattern(document["entity_id"], _ENTITY_ID, f"{path}.document.entity_id")
    _pattern(document["entity_type"], _TYPE_NAME, f"{path}.document.entity_type")
    _bounded_string(document["name"], 512, f"{path}.document.name")
    _timestamp_text(document["first_observed_at"], f"{path}.document.first_observed_at")
    _parse_reference_pairs(document["evidence_refs"], f"{path}.document.evidence_refs")
    aliases = _array(document.get("aliases", []), f"{path}.document.aliases")
    normalized_aliases = tuple(
        _bounded_string(alias, 512, f"{path}.document.aliases[]") for alias in aliases
    )
    if len(set(normalized_aliases)) != len(normalized_aliases):
        raise ReasoningValidationError(f"{path}.document.aliases must be unique")
    _object(document.get("attributes", {}), f"{path}.document.attributes")
    return entity_id


def _validate_traversed_edge(value: object, index: int) -> str:
    path = f"result.operator_results.traversal.edges[{index}]"
    item = _object(value, path)
    _keys(
        item,
        required={"depth", "active", "effective_status", "document", "lifecycle"},
        optional=set(),
        path=path,
    )
    _integer(item["depth"], 0, 4, f"{path}.depth")
    if type(item["active"]) is not bool:
        raise ReasoningValidationError(f"{path}.active must be a boolean")
    if item["effective_status"] not in {"active", "retracted", "superseded"}:
        raise ReasoningValidationError(f"{path}.effective_status is invalid")
    document = _object(item["document"], f"{path}.document")
    _keys(
        document,
        required={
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
        optional={"supersedes_edge_ids"},
        path=f"{path}.document",
    )
    if document["schema_version"] != "praxisledger.graph_edge/v1":
        raise ReasoningValidationError(f"{path}.document schema is invalid")
    edge_id = _pattern(document["edge_id"], _EDGE_ID, f"{path}.document.edge_id")
    _pattern(document["source_entity_id"], _ENTITY_ID, f"{path}.document.source_entity_id")
    _pattern(document["target_entity_id"], _ENTITY_ID, f"{path}.document.target_entity_id")
    _pattern(document["relation_type"], _TYPE_NAME, f"{path}.document.relation_type")
    start = _timestamp_text(document["valid_from"], f"{path}.document.valid_from")
    end_value = document["valid_until"]
    if end_value is not None:
        end = _timestamp_text(end_value, f"{path}.document.valid_until")
        if not _at_or_before(start, end) or start == end:
            raise ReasoningValidationError(f"{path}.document validity interval is invalid")
    _validate_confidence(document["confidence"], f"{path}.document.confidence")
    if document["status"] not in {"active", "retracted", "superseded"}:
        raise ReasoningValidationError(f"{path}.document.status is invalid")
    _parse_reference_pairs(document["evidence_refs"], f"{path}.document.evidence_refs")
    supersedes = _array(
        document.get("supersedes_edge_ids", []), f"{path}.document.supersedes_edge_ids"
    )
    normalized = tuple(
        _pattern(edge, _EDGE_ID, f"{path}.document.supersedes_edge_ids[]") for edge in supersedes
    )
    if len(set(normalized)) != len(normalized):
        raise ReasoningValidationError(f"{path}.document.supersedes_edge_ids must be unique")
    _validate_traversal_lifecycle(item["lifecycle"], f"{path}.lifecycle")
    return edge_id


def _validate_traversed_claim(value: object, index: int) -> tuple[str, tuple[str, ...]]:
    path = f"result.operator_results.traversal.claims[{index}]"
    item = _object(value, path)
    _keys(
        item,
        required={
            "active",
            "effective_status",
            "contradicted_by_claim_ids",
            "document",
            "lifecycle",
        },
        optional=set(),
        path=path,
    )
    if type(item["active"]) is not bool:
        raise ReasoningValidationError(f"{path}.active must be a boolean")
    if item["effective_status"] not in {"accepted", "candidate", "retracted", "superseded"}:
        raise ReasoningValidationError(f"{path}.effective_status is invalid")
    document = _validate_claim_document(_object(item["document"], f"{path}.document"))
    values = _array(item["contradicted_by_claim_ids"], f"{path}.contradicted_by_claim_ids")
    if len(values) > 1_000:
        raise ReasoningResourceLimitError(
            f"{path}.contradicted_by_claim_ids has more than 1000 values"
        )
    contradicted_by = tuple(
        _pattern(value, _CLAIM_ID, f"{path}.contradicted_by_claim_ids[]") for value in values
    )
    if tuple(sorted(set(contradicted_by))) != contradicted_by:
        raise ReasoningValidationError(
            f"{path}.contradicted_by_claim_ids must be sorted and unique"
        )
    _validate_traversal_lifecycle(item["lifecycle"], f"{path}.lifecycle")
    return cast(str, document["claim_id"]), contradicted_by


def _validate_traversal_lifecycle(value: object, path: str) -> None:
    values = _array(value, path)
    if len(values) > 1:
        raise ReasoningResourceLimitError(f"{path} has more than one transition")
    for raw in values:
        item = _object(raw, f"{path}[]")
        _keys(
            item,
            required={"effective_at", "status", "evidence_refs"},
            optional={"replacement_id"},
            path=f"{path}[]",
        )
        _timestamp_text(item["effective_at"], f"{path}.effective_at")
        status = item["status"]
        if status not in {"retracted", "superseded"}:
            raise ReasoningValidationError(f"{path}.status is invalid")
        replacement = item.get("replacement_id")
        if status == "superseded":
            if not isinstance(replacement, str) or (
                _EDGE_ID.fullmatch(replacement) is None and _CLAIM_ID.fullmatch(replacement) is None
            ):
                raise ReasoningValidationError(f"{path}.replacement_id is invalid")
        elif replacement is not None:
            raise ReasoningValidationError(f"{path}.replacement_id is not allowed")
        _parse_reference_pairs(item["evidence_refs"], f"{path}.evidence_refs")


def _validate_traversal_conflict(value: object, index: int) -> tuple[str, str]:
    path = f"result.operator_results.traversal.conflicts[{index}]"
    item = _object(value, path)
    _keys(
        item,
        required={"left_claim_id", "right_claim_id", "effective_at", "evidence_refs"},
        optional=set(),
        path=path,
    )
    left = _pattern(item["left_claim_id"], _CLAIM_ID, f"{path}.left_claim_id")
    right = _pattern(item["right_claim_id"], _CLAIM_ID, f"{path}.right_claim_id")
    if left >= right:
        raise ReasoningValidationError(f"{path} claim IDs are not canonical")
    _timestamp_text(item["effective_at"], f"{path}.effective_at")
    _parse_reference_pairs(item["evidence_refs"], f"{path}.evidence_refs")
    return left, right


def _validate_confidence(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReasoningValidationError(f"{path} must be a number")
    normalized = float(value)
    if not math.isfinite(normalized) or not 0 <= normalized <= 1:
        raise ReasoningValidationError(f"{path} must be between 0 and 1")
    return normalized


def _validate_nested_result_fingerprint(root: Mapping[str, object], path: str) -> None:
    supplied = _pattern(root["result_fingerprint"], _DIGEST, f"{path}.result_fingerprint")
    unsigned = dict(root)
    del unsigned["result_fingerprint"]
    if supplied != fingerprint(unsigned):
        raise ReasoningValidationError(f"{path} result_fingerprint does not authenticate")


def _validate_operator_result_links(
    retrieval: Mapping[str, object] | None,
    traversal: Mapping[str, object] | None,
    selected: tuple[SelectedEvidence, ...],
    source_claims: tuple[dict[str, Any], ...],
    conflicts: tuple[ActiveConflict, ...],
    deltas: tuple[LifecycleDelta, ...],
    request: ReasonRequest,
    policy: ReasonPolicy | None = None,
) -> None:
    selected_policy = _validated_reason_policy(policy)
    retrieval_refs: set[tuple[str, str]] = set()
    if retrieval is not None:
        for raw_hit in _array(retrieval["hits"], "stored retrieval hits"):
            hit = _object(raw_hit, "stored retrieval hit")
            for raw_citation in _array(hit["citations"], "stored retrieval citations"):
                citation = _bounded_string(raw_citation, 512, "stored retrieval citation")
                reference = _observation_reference(citation)
                if reference is not None:
                    retrieval_refs.add(reference)

    traversal_refs: set[tuple[str, str]] = set()
    all_claim_documents: dict[str, dict[str, Any]] = {}
    active_claim_documents: dict[str, dict[str, Any]] = {}
    traversal_conflicts: set[ActiveConflict] = set()
    traversal_deltas: set[LifecycleDelta] = set()
    if traversal is not None:
        for raw_claim in _array(traversal["claims"], "stored traversal claims"):
            claim_item = _object(raw_claim, "stored traversal claim")
            claim_document = _object(claim_item["document"], "stored traversal claim document")
            claim_id = cast(str, claim_document["claim_id"])
            all_claim_documents[claim_id] = claim_document
            if claim_item["active"] is True:
                active_claim_documents[claim_id] = claim_document
            for reference in _parse_reference_pairs(
                claim_document["evidence_refs"], "stored traversal claim evidence_refs"
            ):
                traversal_refs.add(reference)
            for raw_change in _array(claim_item["lifecycle"], "stored traversal claim lifecycle"):
                change = _object(raw_change, "stored traversal claim lifecycle[]")
                references = _parse_reference_pairs(
                    change["evidence_refs"], "stored traversal lifecycle evidence_refs"
                )
                traversal_refs.update(references)
                effective_at = _timestamp_text(
                    change["effective_at"], "stored traversal lifecycle effective_at"
                )
                if request.query.as_of is not None and _at_or_before(
                    effective_at, request.query.as_of
                ):
                    traversal_deltas.add(
                        LifecycleDelta(
                            claim_id=claim_id,
                            status=cast(Literal["retracted", "superseded"], change["status"]),
                            effective_at=effective_at,
                            replacement_claim_id=cast(str | None, change.get("replacement_id")),
                            evidence_refs=references,
                        )
                    )
        for raw_conflict in _array(traversal["conflicts"], "stored traversal conflicts"):
            conflict = _object(raw_conflict, "stored traversal conflict")
            references = _parse_reference_pairs(
                conflict["evidence_refs"], "stored traversal conflict evidence_refs"
            )
            traversal_refs.update(references)
            traversal_conflicts.add(
                ActiveConflict(
                    left_claim_id=cast(str, conflict["left_claim_id"]),
                    right_claim_id=cast(str, conflict["right_claim_id"]),
                    effective_at=cast(str, conflict["effective_at"]),
                    evidence_refs=references,
                )
            )

    for item in selected:
        reference = (item.event_id, item.observation_id)
        if {"artifact_lookup", "chunk_retrieval"}.intersection(
            item.selected_by
        ) and reference not in retrieval_refs:
            raise ReasoningReplayMismatchError(
                "selected retrieval evidence is absent from the stored retrieval result"
            )
        if {
            "contradiction_fold",
            "delta_computation",
            "evidence_aggregation",
            "claim_derivation",
        }.intersection(item.selected_by) and reference not in traversal_refs:
            raise ReasoningReplayMismatchError(
                "selected graph evidence is absent from the stored traversal result"
            )

    lifecycle_prior_ids = {
        delta.claim_id
        for delta in deltas
        if delta.status == "superseded" and delta.replacement_claim_id is not None
    }
    for claim in source_claims:
        claim_id = cast(str, claim["claim_id"])
        active = active_claim_documents.get(claim_id) == claim
        lifecycle_prior = bool(
            selected_policy.is_v2
            and claim_id in lifecycle_prior_ids
            and all_claim_documents.get(claim_id) == claim
        )
        if not active and not lifecycle_prior:
            raise ReasoningReplayMismatchError(
                "selected source claim is absent from supported stored traversal claims"
            )
    source_claim_ids = {cast(str, claim["claim_id"]) for claim in source_claims}
    for conflict in conflicts:
        if conflict not in traversal_conflicts:
            raise ReasoningReplayMismatchError(
                "active conflict is absent from the stored traversal result"
            )
        if {conflict.left_claim_id, conflict.right_claim_id} - source_claim_ids:
            raise ReasoningReplayMismatchError(
                "active conflict endpoints are absent from selected source claims"
            )
    if set(deltas) != traversal_deltas:
        raise ReasoningReplayMismatchError(
            "lifecycle deltas do not match the stored traversal result"
        )


def _normalized_document(value: Mapping[str, object], source: str) -> dict[str, Any]:
    try:
        encoded = canonical_json(dict(value)).encode("utf-8")
        return parse_json_document(encoded, source=source)
    except (IngestionError, RecursionError, TypeError, ValueError, UnicodeEncodeError) as error:
        raise ReasoningValidationError(f"{source} must be bounded canonical JSON") from error


def _normalized_large_document(value: Mapping[str, object], source: str) -> dict[str, Any]:
    try:
        encoded = canonical_json(dict(value)).encode("utf-8")
    except (RecursionError, TypeError, ValueError, UnicodeEncodeError) as error:
        raise ReasoningReplayMismatchError(f"{source} must be canonical JSON") from error
    if len(encoded) > MAX_REASON_RESULT_BYTES:
        raise ReasoningResourceLimitError(f"{source} exceeds {MAX_REASON_RESULT_BYTES} UTF-8 bytes")
    try:
        result = json.loads(encoded)
    except (RecursionError, json.JSONDecodeError, ValueError) as error:
        raise ReasoningReplayMismatchError(f"{source} is not valid JSON") from error
    if not isinstance(result, dict):
        raise ReasoningReplayMismatchError(f"{source} must be an object")
    return cast(dict[str, Any], result)


def _preflight_tree(value: object) -> None:
    pending: list[tuple[object, int]] = [(value, 1)]
    nodes = 0
    while pending:
        current, depth = pending.pop()
        nodes += 1
        if nodes > 200_000:
            raise ReasoningResourceLimitError(
                "stored reason result contains more than 200000 JSON values"
            )
        if depth > 32:
            raise ReasoningResourceLimitError("stored reason result nesting depth exceeds 32")
        if isinstance(current, dict):
            pending.extend((item, depth + 1) for item in current.values())
        elif isinstance(current, list):
            pending.extend((item, depth + 1) for item in current)


def _keys(
    value: Mapping[str, object],
    *,
    required: set[str],
    optional: set[str],
    path: str,
) -> None:
    missing = required - value.keys()
    unexpected = value.keys() - required - optional
    if missing or unexpected:
        raise ReasoningValidationError(
            f"{path} fields are invalid; missing={sorted(missing)!r}, "
            f"unexpected={sorted(unexpected)!r}"
        )


def _object(value: object, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReasoningValidationError(f"{path} must be an object")
    return cast(dict[str, Any], value)


def _array(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise ReasoningValidationError(f"{path} must be an array")
    return cast(list[object], value)


def _pattern(value: object, pattern: re.Pattern[str], path: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ReasoningValidationError(f"{path} has an invalid value")
    return value


def _bounded_string(value: object, maximum: int, path: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise ReasoningValidationError(f"{path} must contain 1 to {maximum} characters")
    return value


def _integer(value: object, minimum: int, maximum: int, path: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ReasoningValidationError(f"{path} must be an integer between {minimum} and {maximum}")
    return value
