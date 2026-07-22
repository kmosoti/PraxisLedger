"""Versioned fail-closed release-gate policy over authenticated evaluation suites."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, cast

from praxisledger.evaluation import (
    CORPUS_SCHEMA_VERSION,
    REPORT_SCHEMA_VERSION_V2,
    SNAPSHOT_SCHEMA_VERSION,
    canonical_json,
    fingerprint_document,
)
from praxisledger.evaluation_adapters import (
    PROFILE_SCHEMA_VERSION,
    TREATMENTS,
    RuntimeEvaluationError,
    RuntimeEvaluationIOError,
)
from praxisledger.evaluation_runtime import SUITE_SCHEMA_VERSION, EvaluationSuite
from praxisledger.reasoning import REASON_POLICY_SCHEMA_VERSION, REASON_RESULT_SCHEMA_VERSION

GATE_POLICY_SCHEMA_VERSION_V1: Final = "praxisledger.evaluation_gate_policy/v1"
GATE_POLICY_SCHEMA_VERSION: Final = "praxisledger.evaluation_gate_policy/v2"
GATE_RESULT_SCHEMA_VERSION: Final = "praxisledger.evaluation_gate_result/v1"
_MAX_POLICY_BYTES: Final = 1 * 1024 * 1024
_MAX_RESULT_BYTES: Final = 2 * 1024 * 1024
_MAX_RULES: Final = 100
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_SOURCE_REVISION = re.compile(r"^[0-9a-f]{40}$")
_CHECK_ID = re.compile(r"^(?:metric|regression)_[0-9]{3}$")
_AUTHENTICATED_POLICY: Final = object()
_REQUIRED_V2_SUITE_SCHEMA_VERSIONS: Final[Mapping[str, str]] = {
    "answer": "praxisledger.answer/v1",
    "evaluation_corpus": CORPUS_SCHEMA_VERSION,
    "evaluation_report": REPORT_SCHEMA_VERSION_V2,
    "evaluation_runtime_profile": PROFILE_SCHEMA_VERSION,
    "evaluation_snapshot": SNAPSHOT_SCHEMA_VERSION,
    "evaluation_suite": SUITE_SCHEMA_VERSION,
    "query": "praxisledger.query/v1",
    "reason_policy": REASON_POLICY_SCHEMA_VERSION,
    "reason_request": "praxisledger.reason_request/v1",
    "reason_result": REASON_RESULT_SCHEMA_VERSION,
    "retrieval_request": "praxisledger.retrieval_request/v1",
    "retrieval_result": "praxisledger.retrieval_result/v1",
    "traversal_request": "praxisledger.traversal_request/v1",
    "traversal_result": "praxisledger.traversal_result/v1",
}
_METRIC_DIRECTIONS: Final[Mapping[str, str]] = {
    "evidence_precision_at_k": "higher",
    "evidence_recall_at_k": "higher",
    "exact_match_rate": "higher",
    "normalized_match_rate": "higher",
    "unsupported_claim_rate": "lower",
    "temporal_correctness_rate": "higher",
    "contradiction_correctness_rate": "higher",
    "abstention_correctness_rate": "higher",
    "citation_integrity_rate": "higher",
    "latency.p50_ms": "lower",
    "latency.p95_ms": "lower",
    "brier_score": "lower",
    "confidence_accuracy_gap": "lower",
}

type Enforcement = Literal["advisory", "required"]
type Comparator = Literal["maximum", "minimum"]


@dataclass(frozen=True, slots=True)
class MetricRule:
    treatment: str
    metric: str
    comparator: Comparator
    threshold: float
    enforcement: Enforcement

    def as_dict(self) -> dict[str, object]:
        return {
            "comparator": self.comparator,
            "enforcement": self.enforcement,
            "metric": self.metric,
            "threshold": self.threshold,
            "treatment": self.treatment,
        }


@dataclass(frozen=True, slots=True)
class RegressionRule:
    treatment: str
    baseline_treatment: str
    metric: str
    maximum_regression: float
    enforcement: Enforcement

    def as_dict(self) -> dict[str, object]:
        return {
            "baseline_treatment": self.baseline_treatment,
            "enforcement": self.enforcement,
            "maximum_regression": self.maximum_regression,
            "metric": self.metric,
            "treatment": self.treatment,
        }


@dataclass(frozen=True, slots=True)
class EvaluationGatePolicy:
    policy_id: str
    corpus_id: str
    corpus_digest: str
    suite_id: str
    required_treatments: tuple[str, ...]
    latency_mode: Literal["advisory", "binding"]
    rules: tuple[MetricRule, ...]
    regressions: tuple[RegressionRule, ...]
    policy_fingerprint: str
    schema_version: str = GATE_POLICY_SCHEMA_VERSION
    required_schema_versions: tuple[tuple[str, str], ...] = ()
    _authentication: object | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )

    def _body(self) -> dict[str, object]:
        document: dict[str, object] = {
            "corpus_digest": self.corpus_digest,
            "corpus_id": self.corpus_id,
            "latency_mode": self.latency_mode,
            "policy_id": self.policy_id,
            "regressions": [item.as_dict() for item in self.regressions],
            "required_treatments": list(self.required_treatments),
            "rules": [item.as_dict() for item in self.rules],
            "schema_version": self.schema_version,
            "suite_id": self.suite_id,
        }
        if self.schema_version == GATE_POLICY_SCHEMA_VERSION:
            document["required_schema_versions"] = dict(self.required_schema_versions)
        elif self.required_schema_versions:
            raise RuntimeEvaluationError("gate policy v1 must not declare required schema versions")
        return document

    def as_dict(self) -> dict[str, object]:
        document = self._body()
        document["policy_fingerprint"] = self.policy_fingerprint
        return document

    def _is_parser_authenticated(self) -> bool:
        return self._authentication is _AUTHENTICATED_POLICY


@dataclass(frozen=True, slots=True)
class GateCheck:
    check_id: str
    kind: Literal["metric", "regression"]
    treatment: str
    metric: str
    direction: str
    enforcement: Enforcement
    actual: float | None
    baseline: float | None
    baseline_treatment: str | None
    comparator: str
    threshold: float
    passed: bool
    message: str

    def as_dict(self) -> dict[str, object]:
        return {
            "actual": self.actual,
            "baseline": self.baseline,
            "baseline_treatment": self.baseline_treatment,
            "check_id": self.check_id,
            "comparator": self.comparator,
            "direction": self.direction,
            "enforcement": self.enforcement,
            "kind": self.kind,
            "message": self.message,
            "metric": self.metric,
            "passed": self.passed,
            "threshold": self.threshold,
            "treatment": self.treatment,
        }


@dataclass(frozen=True, slots=True)
class EvaluationGateResult:
    policy_id: str
    policy_fingerprint: str
    suite_id: str
    suite_fingerprint: str
    source_revision: str
    corpus_id: str
    corpus_digest: str
    status: Literal["passed", "failed"]
    checks: tuple[GateCheck, ...]
    result_fingerprint: str

    def _body(self) -> dict[str, object]:
        return {
            "checks": [item.as_dict() for item in self.checks],
            "corpus_digest": self.corpus_digest,
            "corpus_id": self.corpus_id,
            "policy_fingerprint": self.policy_fingerprint,
            "policy_id": self.policy_id,
            "schema_version": GATE_RESULT_SCHEMA_VERSION,
            "source_revision": self.source_revision,
            "status": self.status,
            "suite_fingerprint": self.suite_fingerprint,
            "suite_id": self.suite_id,
        }

    def as_dict(self) -> dict[str, object]:
        document = self._body()
        document["result_fingerprint"] = self.result_fingerprint
        return document

    def to_json(self) -> str:
        return canonical_json(self.as_dict())


def load_evaluation_gate_policy(path: str | Path) -> EvaluationGatePolicy:
    """Read and authenticate one bounded gate policy."""

    document = _load_json(Path(path), _MAX_POLICY_BYTES, "evaluation gate policy")
    return parse_evaluation_gate_policy(document)


def load_evaluation_gate_result(path: str | Path) -> EvaluationGateResult:
    """Read and authenticate one bounded persisted gate result."""

    document = _load_json(Path(path), _MAX_RESULT_BYTES, "evaluation gate result")
    return parse_evaluation_gate_result(document)


def publish_evaluation_gate_result(result: EvaluationGateResult, path: str | Path) -> None:
    """Publish an authenticated gate result to one fresh regular file."""

    target = Path(path)
    parent = target.parent
    _require_no_symlink_ancestors(parent)
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise RuntimeEvaluationIOError(
            f"cannot create evaluation gate output parent {parent}"
        ) from error
    _require_no_symlink_ancestors(parent)
    payload = (result.to_json() + "\n").encode("utf-8")
    if len(payload) > _MAX_RESULT_BYTES:
        raise RuntimeEvaluationError("evaluation gate result exceeds the byte limit")
    try:
        with target.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        raise RuntimeEvaluationIOError(
            f"cannot publish fresh evaluation gate result {target}"
        ) from error


def parse_evaluation_gate_policy(document: object) -> EvaluationGatePolicy:
    """Validate exact treatment binding, directions, latency policy, and fingerprint."""

    root = _object(document, "policy")
    schema_version = root.get("schema_version")
    required_fields = {
        "schema_version",
        "policy_id",
        "corpus_id",
        "corpus_digest",
        "suite_id",
        "required_treatments",
        "latency_mode",
        "rules",
        "regressions",
        "policy_fingerprint",
    }
    if schema_version == GATE_POLICY_SCHEMA_VERSION:
        required_fields.add("required_schema_versions")
    elif schema_version != GATE_POLICY_SCHEMA_VERSION_V1:
        raise RuntimeEvaluationError("policy.schema_version is not supported")
    _keys(root, required_fields, "policy")
    policy_id = _pattern(root["policy_id"], _ID, "policy.policy_id")
    corpus_id = _pattern(root["corpus_id"], _ID, "policy.corpus_id")
    corpus_digest = _pattern(root["corpus_digest"], _DIGEST, "policy.corpus_digest")
    suite_id = _pattern(root["suite_id"], _ID, "policy.suite_id")
    if schema_version == GATE_POLICY_SCHEMA_VERSION:
        if suite_id != "alpha-runtime-v2":
            raise RuntimeEvaluationError("gate policy v2 must bind suite_id 'alpha-runtime-v2'")
        required_schema_versions = _string_map(
            root["required_schema_versions"],
            "policy.required_schema_versions",
        )
        if required_schema_versions != _REQUIRED_V2_SUITE_SCHEMA_VERSIONS:
            raise RuntimeEvaluationError(
                "gate policy v2 required schema versions differ from the runtime suite"
            )
    else:
        if suite_id != "alpha-runtime-v1":
            raise RuntimeEvaluationError("gate policy v1 must bind suite_id 'alpha-runtime-v1'")
        required_schema_versions = {}
    treatment_values = _array(root["required_treatments"], "policy.required_treatments", 20)
    treatments = tuple(
        _string(item, "policy.required_treatments[]", 200) for item in treatment_values
    )
    if treatments != TREATMENTS:
        raise RuntimeEvaluationError("policy.required_treatments must equal the fixed suite order")
    latency_mode = root["latency_mode"]
    if latency_mode not in {"advisory", "binding"}:
        raise RuntimeEvaluationError("policy.latency_mode is invalid")
    rules = tuple(
        _parse_metric_rule(value, f"policy.rules[{index}]")
        for index, value in enumerate(_array(root["rules"], "policy.rules", _MAX_RULES))
    )
    regressions = tuple(
        _parse_regression_rule(value, f"policy.regressions[{index}]")
        for index, value in enumerate(_array(root["regressions"], "policy.regressions", _MAX_RULES))
    )
    if not rules:
        raise RuntimeEvaluationError("policy.rules must not be empty")
    rule_ids = tuple((item.treatment, item.metric) for item in rules)
    if rule_ids != tuple(sorted(set(rule_ids))):
        raise RuntimeEvaluationError("policy.rules must be sorted and unique")
    regression_ids = tuple(
        (item.treatment, item.baseline_treatment, item.metric) for item in regressions
    )
    if regression_ids != tuple(sorted(set(regression_ids))):
        raise RuntimeEvaluationError("policy.regressions must be sorted and unique")
    if latency_mode == "advisory":
        for item in (*rules, *regressions):
            if item.metric.startswith("latency.") and item.enforcement != "advisory":
                raise RuntimeEvaluationError(
                    "latency checks must be advisory when latency_mode is advisory"
                )
    supplied = _pattern(root["policy_fingerprint"], _DIGEST, "policy.policy_fingerprint")
    body = dict(root)
    del body["policy_fingerprint"]
    if fingerprint_document(body) != supplied:
        raise RuntimeEvaluationError("gate policy fingerprint does not match its body")
    policy = EvaluationGatePolicy(
        policy_id=policy_id,
        corpus_id=corpus_id,
        corpus_digest=corpus_digest,
        suite_id=suite_id,
        required_treatments=treatments,
        latency_mode=cast(Literal["advisory", "binding"], latency_mode),
        rules=rules,
        regressions=regressions,
        policy_fingerprint=supplied,
        schema_version=cast(str, schema_version),
        required_schema_versions=tuple(sorted(required_schema_versions.items())),
    )
    object.__setattr__(policy, "_authentication", _AUTHENTICATED_POLICY)
    return policy


def evaluate_evaluation_gate(
    suite: EvaluationSuite, policy: EvaluationGatePolicy
) -> EvaluationGateResult:
    """Apply every required and advisory rule to an authenticated suite."""

    if (
        policy.corpus_id != suite.corpus_id
        or policy.corpus_digest != suite.corpus_digest
        or policy.suite_id != suite.suite_id
    ):
        raise RuntimeEvaluationError("gate policy does not bind the supplied suite")
    if policy.schema_version == GATE_POLICY_SCHEMA_VERSION and (
        policy.required_schema_versions != suite.schema_versions
        or policy.required_schema_versions
        != tuple(sorted(_REQUIRED_V2_SUITE_SCHEMA_VERSIONS.items()))
    ):
        raise RuntimeEvaluationError(
            "gate policy required schema versions do not bind the supplied suite"
        )
    if policy.required_treatments != tuple(report.treatment for report in suite.reports):
        raise RuntimeEvaluationError("gate policy treatment order differs from suite")
    if not suite._is_parser_authenticated():
        raise RuntimeEvaluationError(
            "gate suite instance is not authenticated by a suite parser or runner"
        )
    if not policy._is_parser_authenticated():
        raise RuntimeEvaluationError(
            "gate policy instance is not authenticated by the policy parser"
        )
    if fingerprint_document(suite._body()) != suite.suite_fingerprint:
        raise RuntimeEvaluationError("gate suite instance is not authenticated")
    if fingerprint_document(policy._body()) != policy.policy_fingerprint:
        raise RuntimeEvaluationError("gate policy instance is not authenticated")
    metrics_by_treatment = {
        report.treatment: _flatten_metrics(report.metrics()) for report in suite.reports
    }
    checks: list[GateCheck] = []
    for index, rule in enumerate(policy.rules, start=1):
        actual = metrics_by_treatment[rule.treatment].get(rule.metric)
        passed = actual is not None and (
            actual >= rule.threshold if rule.comparator == "minimum" else actual <= rule.threshold
        )
        checks.append(
            GateCheck(
                check_id=f"metric_{index:03d}",
                kind="metric",
                treatment=rule.treatment,
                metric=rule.metric,
                direction=_METRIC_DIRECTIONS[rule.metric],
                enforcement=rule.enforcement,
                actual=actual,
                baseline=None,
                baseline_treatment=None,
                comparator=rule.comparator,
                threshold=rule.threshold,
                passed=passed,
                message=(
                    "metric satisfies threshold"
                    if passed
                    else "metric is null or violates threshold"
                ),
            )
        )
    for index, rule in enumerate(policy.regressions, start=1):
        actual = metrics_by_treatment[rule.treatment].get(rule.metric)
        baseline = metrics_by_treatment[rule.baseline_treatment].get(rule.metric)
        direction = _METRIC_DIRECTIONS[rule.metric]
        if actual is None or baseline is None:
            passed = False
        elif direction == "higher":
            passed = actual >= baseline - rule.maximum_regression
        else:
            passed = actual <= baseline + rule.maximum_regression
        checks.append(
            GateCheck(
                check_id=f"regression_{index:03d}",
                kind="regression",
                treatment=rule.treatment,
                metric=rule.metric,
                direction=direction,
                enforcement=rule.enforcement,
                actual=actual,
                baseline=baseline,
                baseline_treatment=rule.baseline_treatment,
                comparator="maximum_regression",
                threshold=rule.maximum_regression,
                passed=passed,
                message=(
                    "metric remains within regression allowance"
                    if passed
                    else "metric is null or exceeds regression allowance"
                ),
            )
        )
    checks.sort(key=lambda item: item.check_id)
    status: Literal["passed", "failed"] = (
        "passed"
        if all(item.passed for item in checks if item.enforcement == "required")
        else "failed"
    )
    provisional = EvaluationGateResult(
        policy_id=policy.policy_id,
        policy_fingerprint=policy.policy_fingerprint,
        suite_id=suite.suite_id,
        suite_fingerprint=suite.suite_fingerprint,
        source_revision=suite.source_revision,
        corpus_id=suite.corpus_id,
        corpus_digest=suite.corpus_digest,
        status=status,
        checks=tuple(checks),
        result_fingerprint="",
    )
    return EvaluationGateResult(
        policy_id=provisional.policy_id,
        policy_fingerprint=provisional.policy_fingerprint,
        suite_id=provisional.suite_id,
        suite_fingerprint=provisional.suite_fingerprint,
        source_revision=provisional.source_revision,
        corpus_id=provisional.corpus_id,
        corpus_digest=provisional.corpus_digest,
        status=provisional.status,
        checks=provisional.checks,
        result_fingerprint=fingerprint_document(provisional._body()),
    )


def parse_evaluation_gate_result(document: object) -> EvaluationGateResult:
    """Authenticate one persisted gate result without rerunning policy evaluation."""

    root = _object(document, "gate_result")
    _keys(
        root,
        {
            "schema_version",
            "policy_id",
            "policy_fingerprint",
            "suite_id",
            "suite_fingerprint",
            "source_revision",
            "corpus_id",
            "corpus_digest",
            "status",
            "checks",
            "result_fingerprint",
        },
        "gate_result",
    )
    if root["schema_version"] != GATE_RESULT_SCHEMA_VERSION:
        raise RuntimeEvaluationError(
            f"gate_result.schema_version must be {GATE_RESULT_SCHEMA_VERSION!r}"
        )
    checks = tuple(
        _parse_gate_check(value, f"gate_result.checks[{index}]")
        for index, value in enumerate(_array(root["checks"], "gate_result.checks", 200))
    )
    if not checks or tuple(item.check_id for item in checks) != tuple(
        sorted({item.check_id for item in checks})
    ):
        raise RuntimeEvaluationError("gate_result.checks must be non-empty, sorted, and unique")
    status = root["status"]
    if status not in {"passed", "failed"}:
        raise RuntimeEvaluationError("gate_result.status is invalid")
    expected_status = (
        "passed"
        if all(item.passed for item in checks if item.enforcement == "required")
        else "failed"
    )
    if status != expected_status:
        raise RuntimeEvaluationError("gate_result.status differs from required checks")
    supplied = _pattern(root["result_fingerprint"], _DIGEST, "gate_result.result_fingerprint")
    body = dict(root)
    del body["result_fingerprint"]
    if fingerprint_document(body) != supplied:
        raise RuntimeEvaluationError("gate result fingerprint does not match its body")
    return EvaluationGateResult(
        policy_id=_pattern(root["policy_id"], _ID, "gate_result.policy_id"),
        policy_fingerprint=_pattern(
            root["policy_fingerprint"], _DIGEST, "gate_result.policy_fingerprint"
        ),
        suite_id=_pattern(root["suite_id"], _ID, "gate_result.suite_id"),
        suite_fingerprint=_pattern(
            root["suite_fingerprint"], _DIGEST, "gate_result.suite_fingerprint"
        ),
        source_revision=_pattern(
            root["source_revision"], _SOURCE_REVISION, "gate_result.source_revision"
        ),
        corpus_id=_pattern(root["corpus_id"], _ID, "gate_result.corpus_id"),
        corpus_digest=_pattern(root["corpus_digest"], _DIGEST, "gate_result.corpus_digest"),
        status=cast(Literal["passed", "failed"], status),
        checks=checks,
        result_fingerprint=supplied,
    )


def _parse_metric_rule(value: object, path: str) -> MetricRule:
    root = _object(value, path)
    _keys(root, {"treatment", "metric", "comparator", "threshold", "enforcement"}, path)
    treatment = _treatment(root["treatment"], f"{path}.treatment")
    metric = _metric(root["metric"], f"{path}.metric")
    comparator = root["comparator"]
    if comparator not in {"minimum", "maximum"}:
        raise RuntimeEvaluationError(f"{path}.comparator is invalid")
    direction = _METRIC_DIRECTIONS[metric]
    if (direction == "higher" and comparator != "minimum") or (
        direction == "lower" and comparator != "maximum"
    ):
        raise RuntimeEvaluationError(f"{path}.comparator inverts the metric direction")
    threshold = _number(root["threshold"], f"{path}.threshold")
    _validate_metric_number(metric, threshold, f"{path}.threshold")
    enforcement = _enforcement(root["enforcement"], f"{path}.enforcement")
    return MetricRule(treatment, metric, cast(Comparator, comparator), threshold, enforcement)


def _parse_regression_rule(value: object, path: str) -> RegressionRule:
    root = _object(value, path)
    _keys(
        root,
        {"treatment", "baseline_treatment", "metric", "maximum_regression", "enforcement"},
        path,
    )
    treatment = _treatment(root["treatment"], f"{path}.treatment")
    baseline = _treatment(root["baseline_treatment"], f"{path}.baseline_treatment")
    if TREATMENTS.index(baseline) >= TREATMENTS.index(treatment):
        raise RuntimeEvaluationError(f"{path}.baseline_treatment must precede treatment")
    metric = _metric(root["metric"], f"{path}.metric")
    maximum = _number(root["maximum_regression"], f"{path}.maximum_regression")
    if maximum < 0:
        raise RuntimeEvaluationError(f"{path}.maximum_regression must be non-negative")
    if not metric.startswith("latency.") and maximum > 1:
        raise RuntimeEvaluationError(
            f"{path}.maximum_regression must be between 0 and 1 for rate metrics"
        )
    return RegressionRule(
        treatment,
        baseline,
        metric,
        maximum,
        _enforcement(root["enforcement"], f"{path}.enforcement"),
    )


def _parse_gate_check(value: object, path: str) -> GateCheck:
    root = _object(value, path)
    _keys(
        root,
        {
            "check_id",
            "kind",
            "treatment",
            "metric",
            "direction",
            "enforcement",
            "actual",
            "baseline",
            "baseline_treatment",
            "comparator",
            "threshold",
            "passed",
            "message",
        },
        path,
    )
    kind = root["kind"]
    if kind not in {"metric", "regression"}:
        raise RuntimeEvaluationError(f"{path}.kind is invalid")
    metric = _metric(root["metric"], f"{path}.metric")
    direction = root["direction"]
    if direction != _METRIC_DIRECTIONS[metric]:
        raise RuntimeEvaluationError(f"{path}.direction differs from metric policy")
    if type(root["passed"]) is not bool:
        raise RuntimeEvaluationError(f"{path}.passed must be a boolean")
    check_id = _pattern(root["check_id"], _CHECK_ID, f"{path}.check_id")
    if not check_id.startswith(f"{kind}_"):
        raise RuntimeEvaluationError(f"{path}.check_id differs from kind")
    treatment = _treatment(root["treatment"], f"{path}.treatment")
    enforcement = _enforcement(root["enforcement"], f"{path}.enforcement")
    actual = _optional_number(root["actual"], f"{path}.actual")
    if actual is not None:
        _validate_metric_number(metric, actual, f"{path}.actual")
    baseline = _optional_number(root["baseline"], f"{path}.baseline")
    if baseline is not None:
        _validate_metric_number(metric, baseline, f"{path}.baseline")
    threshold = _number(root["threshold"], f"{path}.threshold")
    _validate_metric_number(metric, threshold, f"{path}.threshold")
    baseline_treatment_value = root["baseline_treatment"]
    if kind == "metric":
        baseline_treatment = None
        if baseline_treatment_value is not None or baseline is not None:
            raise RuntimeEvaluationError(f"{path} metric checks must not declare a baseline")
        expected_comparator = "minimum" if direction == "higher" else "maximum"
        if root["comparator"] != expected_comparator:
            raise RuntimeEvaluationError(f"{path}.comparator inverts the metric direction")
        expected_passed = actual is not None and (
            actual >= threshold if expected_comparator == "minimum" else actual <= threshold
        )
        expected_message = (
            "metric satisfies threshold"
            if expected_passed
            else "metric is null or violates threshold"
        )
    else:
        if baseline_treatment_value is None:
            raise RuntimeEvaluationError(f"{path} regression checks require baseline_treatment")
        baseline_treatment = _treatment(baseline_treatment_value, f"{path}.baseline_treatment")
        if TREATMENTS.index(baseline_treatment) >= TREATMENTS.index(treatment):
            raise RuntimeEvaluationError(f"{path}.baseline_treatment must precede treatment")
        if root["comparator"] != "maximum_regression" or threshold < 0:
            raise RuntimeEvaluationError(f"{path} regression comparator or threshold is invalid")
        if not metric.startswith("latency.") and threshold > 1:
            raise RuntimeEvaluationError(
                f"{path}.threshold must be between 0 and 1 for rate metrics"
            )
        if actual is None or baseline is None:
            expected_passed = False
        elif direction == "higher":
            expected_passed = actual >= baseline - threshold
        else:
            expected_passed = actual <= baseline + threshold
        expected_message = (
            "metric remains within regression allowance"
            if expected_passed
            else "metric is null or exceeds regression allowance"
        )
    if root["passed"] is not expected_passed or root["message"] != expected_message:
        raise RuntimeEvaluationError(f"{path} decision differs from its metric values")
    return GateCheck(
        check_id=check_id,
        kind=cast(Literal["metric", "regression"], kind),
        treatment=treatment,
        metric=metric,
        direction=cast(str, direction),
        enforcement=enforcement,
        actual=actual,
        baseline=baseline,
        baseline_treatment=baseline_treatment,
        comparator=_string(root["comparator"], f"{path}.comparator", 50),
        threshold=threshold,
        passed=cast(bool, root["passed"]),
        message=_string(root["message"], f"{path}.message", 500),
    )


def _flatten_metrics(metrics: Mapping[str, object]) -> dict[str, float | None]:
    latency = _object(metrics.get("latency"), "metrics.latency")
    values = {
        metric: _optional_number(metrics.get(metric), f"metrics.{metric}")
        for metric in _METRIC_DIRECTIONS
        if not metric.startswith("latency.")
    }
    values["latency.p50_ms"] = _optional_number(latency.get("p50_ms"), "metrics.latency.p50_ms")
    values["latency.p95_ms"] = _optional_number(latency.get("p95_ms"), "metrics.latency.p95_ms")
    return values


def _validate_metric_number(metric: str, value: float, path: str) -> None:
    if metric.startswith("latency."):
        if value < 0:
            raise RuntimeEvaluationError(f"{path} must be non-negative for latency")
    elif not 0 <= value <= 1:
        raise RuntimeEvaluationError(f"{path} must be between 0 and 1 for rate metrics")


def _load_json(path: Path, maximum: int, label: str) -> dict[str, object]:
    payload = _read_regular_file(path, maximum, label)
    try:
        value: object = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeEvaluationError(f"{label} must be UTF-8 JSON") from error
    return _object(value, label)


def _object(value: object, path: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise RuntimeEvaluationError(f"{path} must be an object")
    return cast(dict[str, Any], value)


def _string_map(value: object, path: str) -> dict[str, str]:
    root = _object(value, path)
    if not 1 <= len(root) <= 100:
        raise RuntimeEvaluationError(f"{path} must contain 1 to 100 entries")
    values: dict[str, str] = {}
    for key, item in root.items():
        if not 1 <= len(key) <= 200:
            raise RuntimeEvaluationError(f"{path} keys must contain 1 to 200 characters")
        values[key] = _string(item, f"{path}.{key}", 200)
    return values


def _array(value: object, path: str, maximum: int) -> list[Any]:
    if not isinstance(value, list) or len(value) > maximum:
        raise RuntimeEvaluationError(f"{path} must be an array of at most {maximum} values")
    return cast(list[Any], value)


def _keys(value: Mapping[str, object], required: set[str], path: str) -> None:
    if set(value) != required:
        raise RuntimeEvaluationError(f"{path} fields differ from the closed contract")


def _string(value: object, path: str, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise RuntimeEvaluationError(f"{path} must contain 1 to {maximum} characters")
    return value


def _pattern(value: object, pattern: re.Pattern[str], path: str) -> str:
    text = _string(value, path, 200)
    if pattern.fullmatch(text) is None:
        raise RuntimeEvaluationError(f"{path} has an invalid value")
    return text


def _number(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeEvaluationError(f"{path} must be a finite number")
    number = float(value)
    if not math.isfinite(number) or (number == 0 and math.copysign(1.0, number) < 0):
        raise RuntimeEvaluationError(f"{path} must be finite and not negative zero")
    return number


def _optional_number(value: object, path: str) -> float | None:
    return None if value is None else _number(value, path)


def _metric(value: object, path: str) -> str:
    metric = _string(value, path, 100)
    if metric not in _METRIC_DIRECTIONS:
        raise RuntimeEvaluationError(f"{path} is not a supported metric")
    return metric


def _treatment(value: object, path: str) -> str:
    treatment = _string(value, path, 200)
    if treatment not in TREATMENTS:
        raise RuntimeEvaluationError(f"{path} is not a suite treatment")
    return treatment


def _enforcement(value: object, path: str) -> Enforcement:
    if value not in {"advisory", "required"}:
        raise RuntimeEvaluationError(f"{path} is invalid")
    return cast(Enforcement, value)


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
        raise RuntimeEvaluationIOError(f"cannot read {label} {path}") from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
    payload = b"".join(chunks)
    if len(payload) > maximum:
        raise RuntimeEvaluationError(f"{label} exceeds {maximum} bytes")
    return payload


def _require_no_symlink_ancestors(path: Path) -> None:
    absolute = path.absolute()
    for candidate in (absolute, *absolute.parents):
        if candidate.is_symlink():
            raise RuntimeEvaluationIOError(
                f"evaluation output ancestor must not be a symlink: {candidate}"
            )
