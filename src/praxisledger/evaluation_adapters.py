"""Gold-blind adapters from frozen evaluation tasks to the embedded runtime."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Self, cast

from praxisledger.evaluation import (
    CaseResult,
    EvaluationCorpus,
    EvaluationInputError,
    EvaluationTask,
    canonical_json,
    fingerprint_document,
)
from praxisledger.graph_projection import (
    GraphValidationError,
    ProjectionPolicyError,
    parse_projection_policy,
    parse_timestamp,
)
from praxisledger.ledger import Ledger
from praxisledger.reasoning import ReasonResult

PROFILE_SCHEMA_VERSION: Final = "praxisledger.evaluation_runtime_profile/v1"
ADAPTER_VERSION_V1: Final = "praxisledger.runtime-evaluation-adapter/v1"
ADAPTER_VERSION: Final = "praxisledger.runtime-evaluation-adapter/v2"
TREATMENTS: Final[tuple[str, ...]] = (
    "snapshot-exact",
    "fts5-only",
    "exact-fts5",
    "graph-expansion",
    "graph-temporal",
    "graph-temporal-contradiction",
    "rule-reasoning",
)

type TreatmentName = Literal[
    "snapshot-exact",
    "fts5-only",
    "exact-fts5",
    "graph-expansion",
    "graph-temporal",
    "graph-temporal-contradiction",
    "rule-reasoning",
]

_MAX_PROFILE_BYTES: Final = 4 * 1024 * 1024
_MAX_CASES: Final = 1_000
_MAX_ENTITIES_PER_CASE: Final = 32
_MAX_CLAIMS_PER_CASE: Final = 100
_MAX_CONFLICTS_PER_CASE: Final = 100
_MAX_EXACT_PER_CASE: Final = 32
_MODE_ORDER: Final[tuple[str, ...]] = ("exact", "lexical", "graph", "temporal")
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_CASE_ID = re.compile(r"^case_[a-z0-9][a-z0-9._-]{0,127}$")
_EVENT_ID = re.compile(r"^evt_[a-z0-9][a-z0-9._-]{0,127}$")
_OBSERVATION_ID = re.compile(r"^obs_[a-z0-9][a-z0-9._-]{0,127}$")
_ENTITY_ID = re.compile(r"^ent_[a-z0-9][a-z0-9._-]{0,127}$")
_CLAIM_ID = re.compile(r"^claim_[a-z0-9][a-z0-9._-]{0,127}$")
_TYPE_NAME = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class RuntimeEvaluationError(EvaluationInputError):
    """Stable failure raised by evaluation profile and runtime adapter boundaries."""

    code: str = "invalid_evaluation"
    exit_code: int = 3


class RuntimeEvaluationIOError(RuntimeEvaluationError):
    """Raised when a bounded profile or runtime path cannot be read."""

    code = "input_io"


class RuntimeEvaluationExecutionError(RuntimeEvaluationError):
    """Raised when the embedded runtime cannot execute a declared treatment."""

    code = "runtime_failure"
    exit_code = 5


@dataclass(frozen=True, slots=True)
class RuntimeCaseProfile:
    """Canonical gold-free materialization and retrieval operands for one case."""

    case_id: str
    entities_json: str
    claims_json: str
    conflicts_json: str
    exact_json: str
    lexical_json: str
    reasoning_modes: tuple[str, ...]

    def entities(self) -> list[dict[str, object]]:
        return cast(list[dict[str, object]], json.loads(self.entities_json))

    def claims(self) -> list[dict[str, object]]:
        return cast(list[dict[str, object]], json.loads(self.claims_json))

    def conflicts(self) -> list[dict[str, object]]:
        return cast(list[dict[str, object]], json.loads(self.conflicts_json))

    def exact(self) -> list[dict[str, object]]:
        return cast(list[dict[str, object]], json.loads(self.exact_json))

    def lexical(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.lexical_json))

    def as_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "claims": self.claims(),
            "conflicts": self.conflicts(),
            "entities": self.entities(),
            "exact": self.exact(),
            "lexical": self.lexical(),
            "reasoning_modes": list(self.reasoning_modes),
        }


@dataclass(frozen=True, slots=True)
class RuntimeEvaluationProfile:
    """Validated, corpus-bound adapter profile with deterministic identity."""

    profile_id: str
    corpus_id: str
    corpus_digest: str
    projection_policy_json: str
    cases: tuple[RuntimeCaseProfile, ...]
    canonical_json: str
    profile_fingerprint: str

    def projection_policy(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.projection_policy_json))

    def as_dict(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.canonical_json))

    def case(self, case_id: str) -> RuntimeCaseProfile:
        for item in self.cases:
            if item.case_id == case_id:
                return item
        raise RuntimeEvaluationError(f"runtime profile has no case {case_id!r}")


@dataclass(frozen=True, slots=True)
class RuntimeCaseIdentity:
    """Exact derived identities for one prepared treatment case."""

    case_id: str
    ledger_revision: str
    index_fingerprint: str
    graph_fingerprint: str
    reason_plan_fingerprint: str | None
    reason_result_fingerprint: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "graph_fingerprint": self.graph_fingerprint,
            "index_fingerprint": self.index_fingerprint,
            "ledger_revision": self.ledger_revision,
            "reason_plan_fingerprint": self.reason_plan_fingerprint,
            "reason_result_fingerprint": self.reason_result_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class RuntimeReasonEvidence:
    """Replay-authenticated product result and its exact adapter projection."""

    reason_result: ReasonResult
    case_result: CaseResult


@dataclass(slots=True)
class _PreparedCase:
    task: EvaluationTask
    profile: RuntimeCaseProfile
    ledger: Ledger
    ledger_revision: str
    index_fingerprint: str
    graph_fingerprint: str
    source_evidence_ids: frozenset[str]
    reason_result: ReasonResult | None = None


def load_runtime_evaluation_profile(
    path: str | Path, corpus: EvaluationCorpus
) -> RuntimeEvaluationProfile:
    """Read and validate one bounded runtime profile against an exact corpus."""

    source = Path(path)
    payload = _read_regular_file(source, _MAX_PROFILE_BYTES, "runtime evaluation profile")
    try:
        document: object = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeEvaluationError("runtime evaluation profile must be UTF-8 JSON") from error
    return parse_runtime_evaluation_profile(document, corpus)


def parse_runtime_evaluation_profile(
    document: object, corpus: EvaluationCorpus
) -> RuntimeEvaluationProfile:
    """Validate profile structure, corpus identity, references, and canonical fingerprint."""

    if not isinstance(corpus, EvaluationCorpus):
        raise RuntimeEvaluationError("corpus must be an EvaluationCorpus")
    root = _object(document, "profile")
    _keys(
        root,
        {
            "schema_version",
            "profile_id",
            "corpus_id",
            "corpus_digest",
            "projection_policy",
            "cases",
            "profile_fingerprint",
        },
        "profile",
    )
    if root["schema_version"] != PROFILE_SCHEMA_VERSION:
        raise RuntimeEvaluationError(f"profile.schema_version must be {PROFILE_SCHEMA_VERSION!r}")
    profile_id = _pattern(root["profile_id"], _ID, "profile.profile_id")
    corpus_id = _pattern(root["corpus_id"], _ID, "profile.corpus_id")
    corpus_digest = _pattern(root["corpus_digest"], _DIGEST, "profile.corpus_digest")
    if corpus_id != corpus.corpus_id or corpus_digest != corpus.digest:
        raise RuntimeEvaluationError("runtime profile corpus identity does not match corpus")
    policy = _object(root["projection_policy"], "profile.projection_policy")
    try:
        parse_projection_policy(policy)
    except (GraphValidationError, ProjectionPolicyError) as error:
        raise RuntimeEvaluationError(f"profile.projection_policy is invalid: {error}") from error
    case_documents = _array(root["cases"], "profile.cases", maximum=_MAX_CASES)
    if not case_documents:
        raise RuntimeEvaluationError("profile.cases must not be empty")
    parsed_cases = tuple(
        _parse_case_profile(value, f"profile.cases[{index}]")
        for index, value in enumerate(case_documents)
    )
    case_ids = tuple(item.case_id for item in parsed_cases)
    if case_ids != tuple(sorted(case_ids)) or len(set(case_ids)) != len(case_ids):
        raise RuntimeEvaluationError("profile.cases must have sorted unique case_id values")
    expected_case_ids = tuple(case.case_id for case in corpus.cases)
    if case_ids != expected_case_ids:
        raise RuntimeEvaluationError(
            "runtime profile cases must exactly match the ordered corpus cases"
        )
    for case, profile in zip(corpus.cases, parsed_cases, strict=True):
        _cross_validate_case(case.snapshot_document(), case.query_document(), profile)
    supplied_fingerprint = _pattern(
        root["profile_fingerprint"], _DIGEST, "profile.profile_fingerprint"
    )
    body = dict(root)
    del body["profile_fingerprint"]
    expected_fingerprint = fingerprint_document(body)
    if supplied_fingerprint != expected_fingerprint:
        raise RuntimeEvaluationError("runtime profile fingerprint does not match its body")
    canonical = canonical_json(root)
    return RuntimeEvaluationProfile(
        profile_id=profile_id,
        corpus_id=corpus_id,
        corpus_digest=corpus_digest,
        projection_policy_json=canonical_json(policy),
        cases=parsed_cases,
        canonical_json=canonical,
        profile_fingerprint=supplied_fingerprint,
    )


class RuntimeEvaluationAdapter:
    """One treatment over isolated, prebuilt embedded ledgers."""

    def __init__(
        self,
        tasks: Sequence[EvaluationTask],
        profile: RuntimeEvaluationProfile,
        treatment: TreatmentName,
        application_root: str | Path,
    ) -> None:
        if treatment not in TREATMENTS:
            raise RuntimeEvaluationError(f"unknown runtime treatment {treatment!r}")
        _authenticate_profile_instance(profile)
        if (
            isinstance(tasks, (str, bytes))
            or not isinstance(tasks, Sequence)
            or not 1 <= len(tasks) <= _MAX_CASES
        ):
            raise RuntimeEvaluationError("adapter tasks must contain 1 to 1000 gold-free tasks")
        frozen_tasks = tuple(tasks)
        if any(not isinstance(task, EvaluationTask) for task in frozen_tasks):
            raise RuntimeEvaluationError("adapter tasks must contain only EvaluationTask values")
        if tuple(task.case_id for task in frozen_tasks) != tuple(
            case.case_id for case in profile.cases
        ):
            raise RuntimeEvaluationError(
                "adapter tasks must exactly match runtime profile case order"
            )
        self._profile = profile
        self._treatment = treatment
        self._stack = ExitStack()
        self._closed = False
        self._prepared: dict[str, _PreparedCase] = {}
        root = Path(application_root)
        if root.exists() or root.is_symlink():
            raise RuntimeEvaluationIOError(f"adapter application root already exists: {root}")
        try:
            root.mkdir(parents=True)
            for task in frozen_tasks:
                ledger = self._stack.enter_context(Ledger.open(root / task.case_id))
                case_profile = profile.case(task.case_id)
                self._prepared[task.case_id] = _materialize_case(
                    task, case_profile, profile.projection_policy(), ledger
                )
        except BaseException:
            self._stack.close()
            self._closed = True
            raise

    @property
    def name(self) -> str:
        return self._treatment

    @property
    def version(self) -> str:
        return f"{ADAPTER_VERSION}+{self._profile.profile_fingerprint.removeprefix('sha256:')[:16]}"

    @property
    def treatment(self) -> TreatmentName:
        return self._treatment

    def evaluate(self, task: EvaluationTask) -> CaseResult:
        """Execute only the declared treatment; ledger preparation is outside this call."""

        if self._closed:
            raise RuntimeEvaluationExecutionError("runtime evaluation adapter is closed")
        prepared = self._prepared.get(task.case_id)
        if prepared is None:
            raise RuntimeEvaluationError(f"adapter has no prepared case {task.case_id!r}")
        if (
            task.query_id != prepared.task.query_id
            or task.query_class != prepared.task.query_class
            or task.query_document_json != prepared.task.query_document_json
            or task.snapshot_document_json != prepared.task.snapshot_document_json
            or task.snapshot_digest != prepared.task.snapshot_digest
        ):
            raise RuntimeEvaluationError(
                "evaluation task differs from its prepared gold-free input"
            )
        try:
            return _evaluate_prepared(prepared, self._treatment)
        except RuntimeEvaluationError:
            raise
        except Exception as error:
            raise RuntimeEvaluationExecutionError(
                f"runtime treatment {self._treatment} failed for {task.case_id}"
            ) from error

    def identities(self) -> tuple[RuntimeCaseIdentity, ...]:
        """Return stable prepared identities after any treatment executions."""

        values: list[RuntimeCaseIdentity] = []
        for case_id in sorted(self._prepared):
            prepared = self._prepared[case_id]
            result = prepared.reason_result
            values.append(
                RuntimeCaseIdentity(
                    case_id=case_id,
                    ledger_revision=prepared.ledger_revision,
                    index_fingerprint=prepared.index_fingerprint,
                    graph_fingerprint=prepared.graph_fingerprint,
                    reason_plan_fingerprint=(
                        None if result is None else result.plan.plan_fingerprint
                    ),
                    reason_result_fingerprint=(
                        None if result is None else result.result_fingerprint
                    ),
                )
            )
        return tuple(values)

    def reason_evidence(self, case_id: str) -> RuntimeReasonEvidence:
        """Return the stored rule-reasoning capsule and its exact gold-free projection."""

        if self._closed:
            raise RuntimeEvaluationExecutionError("runtime evaluation adapter is closed")
        prepared = self._prepared.get(case_id)
        if prepared is None:
            raise RuntimeEvaluationError(f"adapter has no prepared case {case_id!r}")
        result = prepared.reason_result
        if result is None:
            raise RuntimeEvaluationExecutionError(
                f"case {case_id!r} has no rule-reasoning execution"
            )
        replayed = prepared.ledger.replay_reasoning(result.execution_id)
        if replayed != result:
            raise RuntimeEvaluationExecutionError(
                f"case {case_id!r} reasoning replay differs from execution"
            )
        return RuntimeReasonEvidence(
            reason_result=replayed,
            case_result=_reason_case_result(prepared, replayed),
        )

    def close(self) -> None:
        if not self._closed:
            self._stack.close()
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def runtime_evaluation_failure_document(error: RuntimeEvaluationError) -> dict[str, object]:
    """Return the stable JSON-first CLI failure branch."""

    return {
        "schema_version": "praxisledger.evaluation_runtime_failure/v1",
        "ok": False,
        "error": {"code": error.code, "message": str(error)[:2_000]},
    }


def _authenticate_profile_instance(profile: RuntimeEvaluationProfile) -> None:
    if not isinstance(profile, RuntimeEvaluationProfile):
        raise RuntimeEvaluationError("adapter profile must be a RuntimeEvaluationProfile")
    body: dict[str, object] = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "profile_id": profile.profile_id,
        "corpus_id": profile.corpus_id,
        "corpus_digest": profile.corpus_digest,
        "projection_policy": profile.projection_policy(),
        "cases": [case.as_dict() for case in profile.cases],
    }
    expected = fingerprint_document(body)
    document = {**body, "profile_fingerprint": expected}
    if profile.profile_fingerprint != expected or profile.canonical_json != canonical_json(
        document
    ):
        raise RuntimeEvaluationError("adapter profile instance is not authenticated")


def _parse_case_profile(value: object, path: str) -> RuntimeCaseProfile:
    root = _object(value, path)
    _keys(
        root,
        {
            "case_id",
            "entities",
            "claims",
            "conflicts",
            "exact",
            "lexical",
            "reasoning_modes",
        },
        path,
    )
    case_id = _pattern(root["case_id"], _CASE_ID, f"{path}.case_id")
    entities = _array(root["entities"], f"{path}.entities", maximum=_MAX_ENTITIES_PER_CASE)
    claims = _array(root["claims"], f"{path}.claims", maximum=_MAX_CLAIMS_PER_CASE)
    conflicts = _array(root["conflicts"], f"{path}.conflicts", maximum=_MAX_CONFLICTS_PER_CASE)
    exact = _array(root["exact"], f"{path}.exact", maximum=_MAX_EXACT_PER_CASE)
    if not entities or not exact:
        raise RuntimeEvaluationError(f"{path}.entities and {path}.exact must not be empty")
    lexical = _object(root["lexical"], f"{path}.lexical")
    reasoning_modes = tuple(
        _string(item, f"{path}.reasoning_modes[]", maximum=20)
        for item in _array(root["reasoning_modes"], f"{path}.reasoning_modes", maximum=4)
    )
    if not reasoning_modes or reasoning_modes != tuple(
        mode for mode in _MODE_ORDER if mode in reasoning_modes
    ):
        raise RuntimeEvaluationError(f"{path}.reasoning_modes must use canonical unique mode order")
    for index, entity in enumerate(entities):
        _validate_entity_profile(entity, f"{path}.entities[{index}]")
    for index, claim in enumerate(claims):
        _validate_claim_profile(claim, f"{path}.claims[{index}]")
    for index, conflict in enumerate(conflicts):
        _validate_conflict_profile(conflict, f"{path}.conflicts[{index}]")
    for index, selector in enumerate(exact):
        _validate_exact_selector(selector, f"{path}.exact[{index}]")
    _validate_lexical(lexical, f"{path}.lexical")
    _require_sorted_unique(
        tuple(cast(str, _object(item, f"{path}.entities[]")["entity_id"]) for item in entities),
        f"{path}.entities",
    )
    _require_sorted_unique(
        tuple(cast(str, _object(item, f"{path}.claims[]")["claim_id"]) for item in claims),
        f"{path}.claims",
    )
    _require_sorted_unique(
        tuple(
            (
                cast(str, _object(item, f"{path}.conflicts[]")["left_claim_id"]),
                cast(str, _object(item, f"{path}.conflicts[]")["right_claim_id"]),
            )
            for item in conflicts
        ),
        f"{path}.conflicts",
    )
    _require_sorted_unique(
        tuple(
            (
                cast(str, _object(item, f"{path}.exact[]")["event_id"]),
                cast(str, _object(item, f"{path}.exact[]")["id"]),
            )
            for item in exact
        ),
        f"{path}.exact",
    )
    return RuntimeCaseProfile(
        case_id=case_id,
        entities_json=canonical_json(entities),
        claims_json=canonical_json(claims),
        conflicts_json=canonical_json(conflicts),
        exact_json=canonical_json(exact),
        lexical_json=canonical_json(lexical),
        reasoning_modes=reasoning_modes,
    )


def _validate_entity_profile(value: object, path: str) -> None:
    root = _object(value, path)
    _keys(root, {"entity_id", "entity_type", "name"}, path)
    _pattern(root["entity_id"], _ENTITY_ID, f"{path}.entity_id")
    _pattern(root["entity_type"], _TYPE_NAME, f"{path}.entity_type")
    _string(root["name"], f"{path}.name", maximum=512)


def _validate_claim_profile(value: object, path: str) -> None:
    root = _object(value, path)
    _keys(
        root,
        {
            "claim_id",
            "source_event_id",
            "source_observation_id",
            "subject_entity_id",
            "predicate",
            "object",
            "valid_from",
            "valid_until",
            "confidence",
            "status",
            "supersedes_claim_ids",
        },
        path,
    )
    _pattern(root["claim_id"], _CLAIM_ID, f"{path}.claim_id")
    _pattern(root["source_event_id"], _EVENT_ID, f"{path}.source_event_id")
    _pattern(root["source_observation_id"], _OBSERVATION_ID, f"{path}.source_observation_id")
    _pattern(root["subject_entity_id"], _ENTITY_ID, f"{path}.subject_entity_id")
    _pattern(root["predicate"], _TYPE_NAME, f"{path}.predicate")
    claim_object = _object(root["object"], f"{path}.object")
    if set(claim_object) not in ({"value"}, {"entity_id"}):
        raise RuntimeEvaluationError(f"{path}.object must contain value or entity_id")
    if "entity_id" in claim_object:
        _pattern(claim_object["entity_id"], _ENTITY_ID, f"{path}.object.entity_id")
    _timestamp(root["valid_from"], f"{path}.valid_from")
    if root["valid_until"] is not None:
        _timestamp(root["valid_until"], f"{path}.valid_until")
    _probability(root["confidence"], f"{path}.confidence")
    if root["status"] not in {"accepted", "candidate"}:
        raise RuntimeEvaluationError(f"{path}.status must be accepted or candidate")
    supersedes = _array(root["supersedes_claim_ids"], f"{path}.supersedes_claim_ids", maximum=32)
    values = tuple(
        _pattern(item, _CLAIM_ID, f"{path}.supersedes_claim_ids[]") for item in supersedes
    )
    if values != tuple(sorted(set(values))):
        raise RuntimeEvaluationError(f"{path}.supersedes_claim_ids must be sorted and unique")


def _validate_conflict_profile(value: object, path: str) -> None:
    root = _object(value, path)
    _keys(root, {"left_claim_id", "right_claim_id", "effective_at"}, path)
    left = _pattern(root["left_claim_id"], _CLAIM_ID, f"{path}.left_claim_id")
    right = _pattern(root["right_claim_id"], _CLAIM_ID, f"{path}.right_claim_id")
    if left >= right:
        raise RuntimeEvaluationError(f"{path} claim IDs must be strictly ordered")
    _timestamp(root["effective_at"], f"{path}.effective_at")


def _validate_exact_selector(value: object, path: str) -> None:
    root = _object(value, path)
    _keys(root, {"kind", "id", "event_id"}, path)
    if root["kind"] != "observation":
        raise RuntimeEvaluationError(f"{path}.kind must be observation")
    _pattern(root["id"], _OBSERVATION_ID, f"{path}.id")
    _pattern(root["event_id"], _EVENT_ID, f"{path}.event_id")


def _validate_lexical(value: Mapping[str, object], path: str) -> None:
    _keys(value, {"match", "terms", "phrases"}, path)
    if value["match"] not in {"all", "any"}:
        raise RuntimeEvaluationError(f"{path}.match is invalid")
    terms = _array(value["terms"], f"{path}.terms", maximum=32)
    phrases = _array(value["phrases"], f"{path}.phrases", maximum=16)
    if not terms and not phrases:
        raise RuntimeEvaluationError(f"{path} must declare a term or phrase")
    for name, values in (("terms", terms), ("phrases", phrases)):
        normalized = tuple(_string(item, f"{path}.{name}[]", maximum=256) for item in values)
        if normalized != tuple(sorted(set(normalized))):
            raise RuntimeEvaluationError(f"{path}.{name} must be sorted and unique")


def _cross_validate_case(
    snapshot: Mapping[str, object], query: Mapping[str, object], profile: RuntimeCaseProfile
) -> None:
    evidence = _array(snapshot.get("evidence"), "snapshot.evidence", maximum=10_000)
    source_refs = {
        (
            _pattern(item["event_id"], _EVENT_ID, "snapshot.evidence[].event_id"),
            _pattern(item["observation_id"], _OBSERVATION_ID, "snapshot.evidence[].observation_id"),
        )
        for item in (_object(value, "snapshot.evidence[]") for value in evidence)
    }
    entity_ids = {
        _string(value, "query.entity_ids[]", maximum=128)
        for value in _array(query["entity_ids"], "query.entity_ids", maximum=32)
    }
    query_retrieval = _object(query["retrieval"], "query.retrieval")
    corpus_modes = {
        _string(value, "query.retrieval.modes[]", maximum=20)
        for value in _array(query_retrieval["modes"], "query.retrieval.modes", maximum=4)
    }
    required_modes = set(corpus_modes)
    if query["query_class"] == "capability_synthesis":
        required_modes.add("temporal")
    if set(profile.reasoning_modes) != required_modes:
        raise RuntimeEvaluationError(
            f"profile {profile.case_id} reasoning modes must equal the corpus modes "
            "plus the deterministic capability-synthesis temporal bridge"
        )
    profile_entity_ids = {cast(str, entity["entity_id"]) for entity in profile.entities()}
    if not entity_ids <= profile_entity_ids:
        raise RuntimeEvaluationError(
            f"profile {profile.case_id} does not materialize every query entity"
        )
    claim_ids: set[str] = set()
    for claim in profile.claims():
        reference = (
            cast(str, claim["source_event_id"]),
            cast(str, claim["source_observation_id"]),
        )
        if reference not in source_refs:
            raise RuntimeEvaluationError(
                f"profile {profile.case_id} claim source is absent from snapshot"
            )
        claim_id = cast(str, claim["claim_id"])
        if claim_id in claim_ids:
            raise RuntimeEvaluationError(f"profile {profile.case_id} has duplicate claims")
        claim_ids.add(claim_id)
        if cast(str, claim["subject_entity_id"]) not in profile_entity_ids:
            raise RuntimeEvaluationError(
                f"profile {profile.case_id} claim subject is absent from entities"
            )
        claim_object = cast(dict[str, object], claim["object"])
        if (
            "entity_id" in claim_object
            and cast(str, claim_object["entity_id"]) not in profile_entity_ids
        ):
            raise RuntimeEvaluationError(
                f"profile {profile.case_id} claim object is absent from entities"
            )
    for claim in profile.claims():
        if set(cast(list[str], claim["supersedes_claim_ids"])) - claim_ids:
            raise RuntimeEvaluationError(
                f"profile {profile.case_id} claim supersedes an absent claim"
            )
    for conflict in profile.conflicts():
        if {
            cast(str, conflict["left_claim_id"]),
            cast(str, conflict["right_claim_id"]),
        } - claim_ids:
            raise RuntimeEvaluationError(
                f"profile {profile.case_id} conflict refers to an absent claim"
            )
    for selector in profile.exact():
        reference = (cast(str, selector["event_id"]), cast(str, selector["id"]))
        if reference not in source_refs and not cast(str, selector["id"]).startswith(
            "obs_no_match_"
        ):
            raise RuntimeEvaluationError(
                f"profile {profile.case_id} exact selector is neither source evidence "
                "nor a declared no-match identity"
            )


def _materialize_case(
    task: EvaluationTask,
    profile: RuntimeCaseProfile,
    projection_policy: Mapping[str, object],
    ledger: Ledger,
) -> _PreparedCase:
    snapshot = _object(task.snapshot_document(), "task.snapshot")
    evidence = [
        _object(value, "task.snapshot.evidence[]")
        for value in _array(snapshot["evidence"], "task.snapshot.evidence", maximum=10_000)
    ]
    by_event: dict[str, dict[str, object]] = {}
    evidence_by_ref: dict[tuple[str, str], dict[str, object]] = {}
    for item in evidence:
        event_id = cast(str, item["event_id"])
        observation_id = cast(str, item["observation_id"])
        evidence_by_ref[(event_id, observation_id)] = item
        event = by_event.setdefault(
            event_id,
            {
                "schema_version": "praxisledger.evidence_event/v1",
                "event_id": event_id,
                "event_type": "evaluation.snapshot.recorded",
                "observed_at": item["observed_at"],
                "recorded_at": item["observed_at"],
                "source": {"system": "praxisledger-evaluation", "producer": "runtime-profile"},
                "observations": [],
            },
        )
        if event["observed_at"] != item["observed_at"]:
            raise RuntimeEvaluationError(
                f"case {task.case_id} reuses an event ID across observed_at values"
            )
        observations = cast(list[dict[str, object]], event["observations"])
        observations.append(
            {
                "observation_id": observation_id,
                "kind": "evaluation.snapshot",
                "body": item["body"],
                "attributes": {
                    "labels": item["labels"],
                    "snapshot_status": item["status"],
                    "valid_until": item.get("valid_until"),
                },
            }
        )
    earliest = min(cast(str, item["observed_at"]) for item in evidence)
    control_event_id = f"evt_eval_control_{task.case_id.removeprefix('case_')}"
    control_observations: list[dict[str, object]] = []
    for index, entity in enumerate(profile.entities(), start=1):
        observation_id = f"obs_eval_entity_{task.case_id.removeprefix('case_')}_{index:03d}"
        entity_id = cast(str, entity["entity_id"])
        control_observations.append(
            {
                "observation_id": observation_id,
                "kind": "entity.asserted",
                "body": f"Evaluation entity anchor {entity_id}.",
                "attributes": {
                    "document": {
                        "schema_version": "praxisledger.entity/v1",
                        "entity_id": entity_id,
                        "entity_type": entity["entity_type"],
                        "name": entity["name"],
                        "aliases": [],
                        "first_observed_at": earliest,
                        "evidence_refs": [
                            {"event_id": control_event_id, "observation_id": observation_id}
                        ],
                        "attributes": {"evaluation_case_id": task.case_id},
                    }
                },
            }
        )
    for index, claim in enumerate(profile.claims(), start=1):
        source_ref = (
            cast(str, claim["source_event_id"]),
            cast(str, claim["source_observation_id"]),
        )
        source = evidence_by_ref[source_ref]
        observation_id = f"obs_eval_claim_{task.case_id.removeprefix('case_')}_{index:03d}"
        event = by_event[source_ref[0]]
        cast(list[dict[str, object]], event["observations"]).append(
            {
                "observation_id": observation_id,
                "kind": "claim.asserted",
                "body": f"Evaluation structured claim {claim['claim_id']}.",
                "attributes": {
                    "document": {
                        "schema_version": "praxisledger.claim/v1",
                        "claim_id": claim["claim_id"],
                        "subject_entity_id": claim["subject_entity_id"],
                        "predicate": claim["predicate"],
                        "object": claim["object"],
                        "valid_from": claim["valid_from"],
                        "valid_until": claim["valid_until"],
                        "confidence": claim["confidence"],
                        "status": claim["status"],
                        "derived_at": source["observed_at"],
                        "evidence_refs": sorted(
                            [
                                {"event_id": source_ref[0], "observation_id": source_ref[1]},
                                {"event_id": source_ref[0], "observation_id": observation_id},
                            ],
                            key=lambda value: (
                                value["event_id"],
                                value["observation_id"],
                            ),
                        ),
                        "supersedes_claim_ids": claim["supersedes_claim_ids"],
                    }
                },
            }
        )
    for index, conflict in enumerate(profile.conflicts(), start=1):
        observation_id = f"obs_eval_conflict_{task.case_id.removeprefix('case_')}_{index:03d}"
        control_observations.append(
            {
                "observation_id": observation_id,
                "kind": "claim.contradicted",
                "body": "Evaluation profile records an explicit claim contradiction.",
                "attributes": {
                    "left_claim_id": conflict["left_claim_id"],
                    "right_claim_id": conflict["right_claim_id"],
                    "effective_at": conflict["effective_at"],
                },
            }
        )
    control_event = {
        "schema_version": "praxisledger.evidence_event/v1",
        "event_id": control_event_id,
        "event_type": "evaluation.control.recorded",
        "observed_at": earliest,
        "recorded_at": earliest,
        "source": {"system": "praxisledger-evaluation", "producer": "runtime-profile"},
        "observations": control_observations,
    }
    ledger.ingest_event(control_event)
    for event_id in sorted(by_event):
        event = by_event[event_id]
        cast(list[dict[str, object]], event["observations"]).sort(
            key=lambda value: cast(str, value["observation_id"])
        )
        ledger.ingest_event(event)
    index_receipt = ledger.rebuild_index()
    graph_receipt = ledger.rebuild_graph(projection_policy)
    if index_receipt.ledger_revision != graph_receipt.ledger_revision:
        raise RuntimeEvaluationExecutionError("prepared index and graph revisions differ")
    source_ids = frozenset(
        f"{event_id}#{observation_id}" for event_id, observation_id in evidence_by_ref
    )
    return _PreparedCase(
        task=task,
        profile=profile,
        ledger=ledger,
        ledger_revision=index_receipt.ledger_revision,
        index_fingerprint=index_receipt.index_fingerprint,
        graph_fingerprint=graph_receipt.graph_fingerprint,
        source_evidence_ids=source_ids,
    )


def _evaluate_prepared(prepared: _PreparedCase, treatment: TreatmentName) -> CaseResult:
    query = _object(prepared.task.query_document(), "task.query")
    limit = cast(int, _object(query["retrieval"], "task.query.retrieval")["limit"])
    if treatment in {"snapshot-exact", "fts5-only", "exact-fts5"}:
        request = _retrieval_request(prepared, treatment, limit)
        result = prepared.ledger.retrieve(request)
        evidence_ids = _retrieval_evidence_ids(result.as_dict(), prepared.source_evidence_ids)
        return _non_answer_result(prepared.task.case_id, evidence_ids, "Retrieval-only treatment.")
    if treatment in {
        "graph-expansion",
        "graph-temporal",
        "graph-temporal-contradiction",
    }:
        retrieval = prepared.ledger.retrieve(_retrieval_request(prepared, "exact-fts5", limit))
        evidence_ids = list(
            _retrieval_evidence_ids(retrieval.as_dict(), prepared.source_evidence_ids)
        )
        as_of = (
            "9999-12-31T23:59:59Z" if treatment == "graph-expansion" else cast(str, query["as_of"])
        )
        request_suffix = prepared.task.case_id.removeprefix("case_")
        traversal = prepared.ledger.traverse_graph(
            {
                "schema_version": "praxisledger.traversal_request/v1",
                "request_id": f"trav_eval_{request_suffix}_{TREATMENTS.index(treatment) + 1}",
                "graph_fingerprint": prepared.graph_fingerprint,
                "start_entity_ids": query["entity_ids"],
                "as_of": as_of,
                "direction": "both",
                "max_depth": 1,
                "max_entities": 32,
                "max_edges": 100,
                "max_claims": 100,
                "relation_types": [],
                "include_inactive": treatment == "graph-expansion",
            }
        )
        active_claim_count = 0
        for item in traversal.claims:
            if treatment != "graph-expansion" and not item.active:
                continue
            active_claim_count += 1
            for reference in item.claim.evidence_refs:
                evidence_ids.append(f"{reference.event_id}#{reference.observation_id}")
        if treatment == "graph-temporal-contradiction":
            claim_by_id = {item.claim.claim_id: item.claim for item in traversal.claims}
            for conflict in traversal.conflicts:
                for claim_id in (conflict.left_claim_id, conflict.right_claim_id):
                    claim = claim_by_id.get(claim_id)
                    if claim is not None:
                        for reference in claim.evidence_refs:
                            evidence_ids.append(f"{reference.event_id}#{reference.observation_id}")
        ordered = tuple(
            value for value in dict.fromkeys(evidence_ids) if value in prepared.source_evidence_ids
        )[:limit]
        reason = "Graph-only treatment."
        if treatment == "graph-temporal" and active_claim_count == 0:
            reason = "The snapshot has no evidence for the requested date."
        elif treatment == "graph-temporal-contradiction" and traversal.conflicts:
            reason = "The snapshot contains unresolved active contradictions."
        return _non_answer_result(prepared.task.case_id, ordered, reason)
    reason_request = _reason_request(prepared, query, limit)
    reason = prepared.ledger.reason(reason_request)
    prepared.reason_result = reason
    return _reason_case_result(prepared, reason)


def _reason_case_result(prepared: _PreparedCase, reason: ReasonResult) -> CaseResult:
    query = prepared.task.query_document()
    retrieval = _object(query["retrieval"], "task.query.retrieval")
    limit = cast(int, retrieval["limit"])
    retrieved: list[str] = []
    retrieval_document = (
        None
        if reason.retrieval_result_json is None
        else cast(dict[str, object], json.loads(reason.retrieval_result_json))
    )
    if retrieval_document is not None:
        retrieved.extend(_retrieval_evidence_ids(retrieval_document, prepared.source_evidence_ids))
    retrieved.extend(
        f"{item.event_id}#{item.observation_id}"
        for item in reason.selected_evidence
        if f"{item.event_id}#{item.observation_id}" in prepared.source_evidence_ids
    )
    ordered_retrieved = tuple(dict.fromkeys(retrieved))[:limit]
    citations = tuple(
        f"{event_id}#{observation_id}"
        for event_id, observation_id, _ in reason.answer.citations
        if f"{event_id}#{observation_id}" in prepared.source_evidence_ids
    )
    return CaseResult(
        case_id=prepared.task.case_id,
        retrieved_evidence_ids=ordered_retrieved,
        answer_status=reason.answer.status,
        answer_text=reason.answer.text,
        abstention_reason=reason.answer.abstention_reason,
        cited_evidence_ids=citations,
        confidence=reason.answer.confidence,
    )


def _retrieval_request(prepared: _PreparedCase, treatment: str, limit: int) -> dict[str, object]:
    request_suffix = prepared.task.case_id.removeprefix("case_")
    treatment_index = TREATMENTS.index(cast(TreatmentName, treatment)) + 1
    document: dict[str, object] = {
        "schema_version": "praxisledger.retrieval_request/v1",
        "request_id": f"ret_eval_{request_suffix}_{treatment_index}",
        "filters": {"observation_kinds": ["evaluation.snapshot"]},
        "limit": limit,
        "ledger_revision": prepared.ledger_revision,
    }
    if treatment in {"snapshot-exact", "exact-fts5"}:
        document["exact"] = prepared.profile.exact()
    if treatment in {"fts5-only", "exact-fts5"}:
        lexical = prepared.profile.lexical()
        document["lexical"] = lexical
    return document


def _reason_request(
    prepared: _PreparedCase, query: Mapping[str, object], limit: int
) -> dict[str, object]:
    modes = set(prepared.profile.reasoning_modes)
    runtime_query = dict(query)
    runtime_retrieval = dict(_object(query["retrieval"], "task.query.retrieval"))
    runtime_retrieval["modes"] = list(prepared.profile.reasoning_modes)
    runtime_query["retrieval"] = runtime_retrieval
    request: dict[str, object] = {
        "schema_version": "praxisledger.reason_request/v1",
        "request_id": f"rsn_eval_{prepared.task.case_id.removeprefix('case_')}",
        "ledger_revision": prepared.ledger_revision,
        "query": runtime_query,
    }
    if modes.intersection({"exact", "lexical"}):
        retrieval: dict[str, object] = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": f"ret_reason_{prepared.task.case_id.removeprefix('case_')}",
            "filters": {"observation_kinds": ["evaluation.snapshot"]},
            "limit": limit,
            "ledger_revision": prepared.ledger_revision,
        }
        if "exact" in modes:
            retrieval["exact"] = prepared.profile.exact()
        if "lexical" in modes:
            lexical = prepared.profile.lexical()
            if lexical is None:
                raise RuntimeEvaluationError(
                    f"profile {prepared.task.case_id} has no lexical operands"
                )
            retrieval["lexical"] = lexical
        request["retrieval_request"] = retrieval
    return request


def _retrieval_evidence_ids(
    result: Mapping[str, object], source_evidence_ids: frozenset[str]
) -> tuple[str, ...]:
    values: list[str] = []
    for raw_hit in cast(list[dict[str, object]], result["hits"]):
        for citation in cast(list[str], raw_hit["citations"]):
            parts = citation.split(":")
            if len(parts) >= 3 and parts[0] == "observation":
                evidence_id = f"{parts[1]}#{parts[2].split('#', 1)[0]}"
                if evidence_id in source_evidence_ids:
                    values.append(evidence_id)
    return tuple(dict.fromkeys(values))


def _non_answer_result(case_id: str, evidence_ids: Sequence[str], reason: str) -> CaseResult:
    ordered = tuple(dict.fromkeys(evidence_ids))
    return CaseResult(
        case_id=case_id,
        retrieved_evidence_ids=ordered,
        answer_status="no_evidence" if not ordered else "abstained",
        answer_text=reason,
        abstention_reason=reason,
        cited_evidence_ids=(),
        confidence=0.0,
    )


def _object(value: object, path: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise RuntimeEvaluationError(f"{path} must be an object")
    return cast(dict[str, Any], value)


def _array(value: object, path: str, *, maximum: int) -> list[Any]:
    if not isinstance(value, list):
        raise RuntimeEvaluationError(f"{path} must be an array")
    if len(value) > maximum:
        raise RuntimeEvaluationError(f"{path} must contain at most {maximum} values")
    return cast(list[Any], value)


def _keys(value: Mapping[str, object], required: set[str], path: str) -> None:
    missing = required - set(value)
    extra = set(value) - required
    if missing or extra:
        raise RuntimeEvaluationError(
            f"{path} fields differ; missing={sorted(missing)!r}, extra={sorted(extra)!r}"
        )


def _pattern(value: object, pattern: re.Pattern[str], path: str) -> str:
    text = _string(value, path, maximum=200)
    if pattern.fullmatch(text) is None:
        raise RuntimeEvaluationError(f"{path} has an invalid value")
    return text


def _string(value: object, path: str, *, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise RuntimeEvaluationError(f"{path} must contain 1 to {maximum} characters")
    return value


def _timestamp(value: object, path: str) -> str:
    try:
        return parse_timestamp(value, path)[0]
    except GraphValidationError as error:
        raise RuntimeEvaluationError(str(error)) from error


def _probability(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeEvaluationError(f"{path} must be a number")
    number = float(value)
    if not 0 <= number <= 1:
        raise RuntimeEvaluationError(f"{path} must be between 0 and 1")
    return number


def _require_sorted_unique(values: tuple[Any, ...], path: str) -> None:
    if values != tuple(sorted(set(values))):
        raise RuntimeEvaluationError(f"{path} must use canonical sorted unique order")


def _read_regular_file(path: Path, maximum: int, label: str) -> bytes:
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise RuntimeEvaluationIOError(f"{label} is not a regular file: {path}")
        chunks: list[bytes] = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except RuntimeEvaluationIOError:
        raise
    except OSError as error:
        raise RuntimeEvaluationIOError(f"cannot load {label} {path}") from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
    payload = b"".join(chunks)
    if len(payload) > maximum:
        raise RuntimeEvaluationError(f"{label} exceeds {maximum} bytes")
    return payload
