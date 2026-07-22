import copy
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import praxisledger.evaluation_gates as gates
import praxisledger.evaluation_runtime as runtime
from praxisledger.evaluation import canonical_json, fingerprint_document
from praxisledger.evaluation_adapters import (
    TREATMENTS,
    RuntimeEvaluationError,
    RuntimeEvaluationIOError,
)
from praxisledger.evaluation_gates import (
    EvaluationGatePolicy,
    evaluate_evaluation_gate,
    load_evaluation_gate_policy,
    load_evaluation_gate_result,
    parse_evaluation_gate_policy,
    parse_evaluation_gate_result,
    publish_evaluation_gate_result,
)
from praxisledger.evaluation_runtime import EvaluationSuite, SuiteReport

CORPUS_DIGEST = "sha256:" + "0" * 64
PROFILE_DIGEST = "sha256:" + "1" * 64
SOURCE_REVISION = "0123456789abcdef0123456789abcdef01234567"


def _metrics(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "case_count": 8,
        "cutoff_k": 10,
        "evidence_precision_at_k": 0.8,
        "evidence_recall_at_k": 1.0,
        "exact_match_rate": 0.0,
        "normalized_match_rate": 0.0,
        "latency": {"p50_ms": 2.0, "p95_ms": 4.0},
        "unsupported_claim_rate": 0.0,
        "temporal_correctness_rate": 1.0,
        "contradiction_correctness_rate": 1.0,
        "abstention_correctness_rate": 1.0,
        "citation_integrity_rate": 1.0,
        "calibration_case_count": 0,
        "brier_score": None,
        "confidence_accuracy_gap": None,
        "reliability_bins": [],
    }
    values.update(overrides)
    return values


def _suite(*, rule_metrics: dict[str, object] | None = None) -> EvaluationSuite:
    reports = tuple(
        SuiteReport(
            treatment=treatment,
            adapter_version="v1",
            file_name=f"{treatment}.json",
            file_digest="sha256:" + f"{index:064x}",
            report_fingerprint="sha256:" + f"{index + 20:064x}",
            metrics_json=canonical_json(
                rule_metrics if treatment == "rule-reasoning" and rule_metrics else _metrics()
            ),
            deltas=(),
        )
        for index, treatment in enumerate(TREATMENTS, start=1)
    )
    provisional = EvaluationSuite(
        suite_id="alpha-runtime-v1",
        source_revision=SOURCE_REVISION,
        corpus_id="praxisledger-alpha-v1",
        corpus_digest=CORPUS_DIGEST,
        corpus_file_digest="sha256:" + "3" * 64,
        runtime_profile_id="alpha-runtime-v1",
        runtime_profile_fingerprint=PROFILE_DIGEST,
        schema_versions=(("evaluation_suite", "v1"),),
        environment=(("python", "3.14"),),
        commands=(("praxisledger", "evaluate", "run-suite"),),
        runtime_cases=(),
        reports=reports,
        suite_fingerprint="",
    )
    return runtime._mark_evaluation_suite_authenticated(
        replace(
            provisional,
            suite_fingerprint=fingerprint_document(provisional._body()),
        )
    )


def _policy_document(
    *,
    rules: list[dict[str, object]] | None = None,
    regressions: list[dict[str, object]] | None = None,
    latency_mode: str = "advisory",
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "schema_version": "praxisledger.evaluation_gate_policy/v1",
        "policy_id": "test-policy-v1",
        "corpus_id": "praxisledger-alpha-v1",
        "corpus_digest": CORPUS_DIGEST,
        "suite_id": "alpha-runtime-v1",
        "required_treatments": list(TREATMENTS),
        "latency_mode": latency_mode,
        "rules": rules
        if rules is not None
        else [
            {
                "treatment": "rule-reasoning",
                "metric": "citation_integrity_rate",
                "comparator": "minimum",
                "threshold": 1.0,
                "enforcement": "required",
            },
            {
                "treatment": "rule-reasoning",
                "metric": "unsupported_claim_rate",
                "comparator": "maximum",
                "threshold": 0.0,
                "enforcement": "required",
            },
        ],
        "regressions": regressions if regressions is not None else [],
    }
    document["policy_fingerprint"] = fingerprint_document(document)
    return document


def _v2_policy_document() -> dict[str, Any]:
    document = _policy_document()
    document.update(
        schema_version="praxisledger.evaluation_gate_policy/v2",
        policy_id="test-policy-v2",
        suite_id="alpha-runtime-v2",
        required_schema_versions=dict(gates._REQUIRED_V2_SUITE_SCHEMA_VERSIONS),
    )
    _resign(document, "policy_fingerprint")
    return document


def _v2_suite() -> EvaluationSuite:
    provisional = replace(
        _suite(),
        suite_id="alpha-runtime-v2",
        schema_versions=tuple(sorted(gates._REQUIRED_V2_SUITE_SCHEMA_VERSIONS.items())),
        suite_fingerprint="",
    )
    return runtime._mark_evaluation_suite_authenticated(
        replace(provisional, suite_fingerprint=fingerprint_document(provisional._body()))
    )


def _resign(document: dict[str, Any], field: str) -> None:
    body = dict(document)
    body.pop(field, None)
    document[field] = fingerprint_document(body)


def test_policy_gate_and_result_round_trip(tmp_path: Path) -> None:
    policy = parse_evaluation_gate_policy(_policy_document())
    result = evaluate_evaluation_gate(_suite(), policy)
    assert result.status == "passed"
    assert [item.check_id for item in result.checks] == ["metric_001", "metric_002"]
    assert all(item.passed for item in result.checks)
    assert result.result_fingerprint == fingerprint_document(result._body())

    parsed = parse_evaluation_gate_result(result.as_dict())
    assert parsed == result
    output = tmp_path / "nested/gate-result.json"
    publish_evaluation_gate_result(result, output)
    assert load_evaluation_gate_result(output) == result
    with pytest.raises(RuntimeEvaluationIOError, match="fresh"):
        publish_evaluation_gate_result(result, output)


def test_v2_policy_binds_structural_suite_schemas_before_thresholds() -> None:
    policy = parse_evaluation_gate_policy(_v2_policy_document())
    result = evaluate_evaluation_gate(_v2_suite(), policy)
    assert policy.schema_version == "praxisledger.evaluation_gate_policy/v2"
    assert policy.required_schema_versions == _v2_suite().schema_versions
    assert result.status == "passed"

    stale = replace(
        _v2_suite(),
        schema_versions=(("evaluation_suite", "praxisledger.evaluation_suite/v1"),),
    )
    with pytest.raises(RuntimeEvaluationError, match="required schema versions"):
        evaluate_evaluation_gate(stale, policy)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update(suite_id="alpha-runtime-v1"), "must bind suite_id"),
        (
            lambda value: value["required_schema_versions"].pop("reason_result"),
            "required schema versions differ",
        ),
        (
            lambda value: (
                value.update(
                    schema_version="praxisledger.evaluation_gate_policy/v1",
                    suite_id="alpha-runtime-v2",
                ),
                value.pop("required_schema_versions"),
            ),
            "must bind suite_id",
        ),
    ],
)
def test_policy_versions_reject_cross_epoch_suite_bindings(mutation: Any, message: str) -> None:
    document = _v2_policy_document()
    mutation(document)
    _resign(document, "policy_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match=message):
        parse_evaluation_gate_policy(document)


def test_gate_reauthenticates_suite_and_policy_bodies_before_metrics() -> None:
    suite = _v2_suite()
    policy = parse_evaluation_gate_policy(_v2_policy_document())

    stale_suite = runtime._mark_evaluation_suite_authenticated(
        replace(suite, suite_fingerprint="sha256:" + "0" * 64)
    )
    with pytest.raises(RuntimeEvaluationError, match="suite instance is not authenticated"):
        evaluate_evaluation_gate(stale_suite, policy)

    stale_policy = replace(policy, policy_fingerprint="sha256:" + "0" * 64)
    object.__setattr__(stale_policy, "_authentication", gates._AUTHENTICATED_POLICY)
    with pytest.raises(RuntimeEvaluationError, match="policy instance is not authenticated"):
        evaluate_evaluation_gate(suite, stale_policy)


def test_v1_policy_object_cannot_smuggle_v2_schema_bindings() -> None:
    policy = parse_evaluation_gate_policy(_policy_document())
    with pytest.raises(RuntimeEvaluationError, match="v1 must not declare"):
        replace(
            policy,
            required_schema_versions=(("evaluation_suite", "praxisledger.evaluation_suite/v1"),),
        ).as_dict()


def test_required_failures_fail_closed_while_advisory_failures_do_not() -> None:
    required = parse_evaluation_gate_policy(_policy_document())
    failed = evaluate_evaluation_gate(
        _suite(rule_metrics=_metrics(citation_integrity_rate=None)), required
    )
    assert failed.status == "failed"
    assert failed.checks[0].actual is None
    assert failed.checks[0].passed is False

    advisory_document = _policy_document(
        rules=[
            {
                "treatment": "rule-reasoning",
                "metric": "citation_integrity_rate",
                "comparator": "minimum",
                "threshold": 1.0,
                "enforcement": "advisory",
            }
        ]
    )
    advisory = parse_evaluation_gate_policy(advisory_document)
    result = evaluate_evaluation_gate(
        _suite(rule_metrics=_metrics(citation_integrity_rate=0.0)), advisory
    )
    assert result.status == "passed"
    assert result.checks[0].passed is False


def test_regressions_respect_metric_direction_and_name_baseline_treatment() -> None:
    policy = parse_evaluation_gate_policy(
        _policy_document(
            rules=[
                {
                    "treatment": "rule-reasoning",
                    "metric": "citation_integrity_rate",
                    "comparator": "minimum",
                    "threshold": 0.0,
                    "enforcement": "advisory",
                }
            ],
            regressions=[
                {
                    "treatment": "rule-reasoning",
                    "baseline_treatment": "graph-temporal-contradiction",
                    "metric": "citation_integrity_rate",
                    "maximum_regression": 0.1,
                    "enforcement": "required",
                },
                {
                    "treatment": "rule-reasoning",
                    "baseline_treatment": "graph-temporal-contradiction",
                    "metric": "unsupported_claim_rate",
                    "maximum_regression": 0.1,
                    "enforcement": "required",
                },
            ],
        )
    )
    passed = evaluate_evaluation_gate(
        _suite(rule_metrics=_metrics(citation_integrity_rate=0.95, unsupported_claim_rate=0.05)),
        policy,
    )
    assert passed.status == "passed"
    regressions = [item for item in passed.checks if item.kind == "regression"]
    assert all(item.baseline_treatment == "graph-temporal-contradiction" for item in regressions)
    assert all(item.passed for item in regressions)
    assert policy.as_dict()["regressions"]
    assert parse_evaluation_gate_result(passed.as_dict()) == passed

    failed = evaluate_evaluation_gate(
        _suite(rule_metrics=_metrics(citation_integrity_rate=0.8, unsupported_claim_rate=0.2)),
        policy,
    )
    assert failed.status == "failed"
    assert all(not item.passed for item in failed.checks if item.kind == "regression")

    unavailable = evaluate_evaluation_gate(
        _suite(rule_metrics=_metrics(citation_integrity_rate=None)), policy
    )
    assert unavailable.status == "failed"
    assert any(
        item.kind == "regression" and item.actual is None and not item.passed
        for item in unavailable.checks
    )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update(schema_version="v2"), "schema_version"),
        (
            lambda value: value.update(required_treatments=list(reversed(TREATMENTS))),
            "fixed suite order",
        ),
        (lambda value: value["rules"].reverse(), "sorted and unique"),
        (lambda value: value["rules"][0].update(comparator="maximum"), "inverts"),
        (lambda value: value["rules"][0].update(threshold=1.1), "between 0 and 1"),
        (lambda value: value["rules"][0].update(metric="invented"), "supported metric"),
        (lambda value: value["rules"][0].update(treatment="invented"), "suite treatment"),
        (lambda value: value.update(latency_mode="invented"), "latency_mode"),
    ],
)
def test_policy_parser_rejects_invalid_semantics(mutation: Any, message: str) -> None:
    document = copy.deepcopy(_policy_document())
    mutation(document)
    _resign(document, "policy_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match=message):
        parse_evaluation_gate_policy(document)


def test_policy_rejects_binding_latency_and_regression_errors() -> None:
    latency = _policy_document(
        rules=[
            {
                "treatment": "rule-reasoning",
                "metric": "latency.p95_ms",
                "comparator": "maximum",
                "threshold": 10.0,
                "enforcement": "required",
            }
        ]
    )
    with pytest.raises(RuntimeEvaluationError, match="latency checks must be advisory"):
        parse_evaluation_gate_policy(latency)

    backwards = _policy_document(
        regressions=[
            {
                "treatment": "snapshot-exact",
                "baseline_treatment": "rule-reasoning",
                "metric": "citation_integrity_rate",
                "maximum_regression": 0.1,
                "enforcement": "advisory",
            }
        ]
    )
    with pytest.raises(RuntimeEvaluationError, match="must precede"):
        parse_evaluation_gate_policy(backwards)

    negative = _policy_document(
        regressions=[
            {
                "treatment": "rule-reasoning",
                "baseline_treatment": "snapshot-exact",
                "metric": "citation_integrity_rate",
                "maximum_regression": -0.1,
                "enforcement": "advisory",
            }
        ]
    )
    with pytest.raises(RuntimeEvaluationError, match="non-negative"):
        parse_evaluation_gate_policy(negative)

    too_large = _policy_document(
        regressions=[
            {
                "treatment": "rule-reasoning",
                "baseline_treatment": "snapshot-exact",
                "metric": "citation_integrity_rate",
                "maximum_regression": 1.1,
                "enforcement": "advisory",
            }
        ]
    )
    with pytest.raises(RuntimeEvaluationError, match="between 0 and 1"):
        parse_evaluation_gate_policy(too_large)

    binding = copy.deepcopy(latency)
    binding["latency_mode"] = "binding"
    _resign(binding, "policy_fingerprint")
    assert parse_evaluation_gate_policy(binding).latency_mode == "binding"


def test_gate_rejects_stale_suite_binding() -> None:
    policy = parse_evaluation_gate_policy(_policy_document())
    with pytest.raises(RuntimeEvaluationError, match="does not bind"):
        evaluate_evaluation_gate(replace(_suite(), corpus_id="stale"), policy)
    with pytest.raises(RuntimeEvaluationError, match="treatment order"):
        evaluate_evaluation_gate(
            replace(_suite(), reports=tuple(reversed(_suite().reports))), policy
        )


def test_gate_authenticates_public_suite_and_policy_instances() -> None:
    suite = _suite()
    changed_report = replace(
        suite.reports[-1],
        metrics_json=canonical_json(_metrics(citation_integrity_rate=0.0)),
    )
    stale_suite = replace(suite, reports=(*suite.reports[:-1], changed_report))
    policy = parse_evaluation_gate_policy(_policy_document())
    with pytest.raises(RuntimeEvaluationError, match="suite instance is not authenticated"):
        evaluate_evaluation_gate(stale_suite, policy)

    stale_policy = replace(policy, policy_fingerprint="sha256:" + "f" * 64)
    with pytest.raises(RuntimeEvaluationError, match="policy instance is not authenticated"):
        evaluate_evaluation_gate(suite, stale_policy)

    invented_suite = replace(
        stale_suite,
        suite_fingerprint=fingerprint_document(stale_suite._body()),
    )
    assert fingerprint_document(invented_suite._body()) == invented_suite.suite_fingerprint
    with pytest.raises(RuntimeEvaluationError, match="suite instance is not authenticated"):
        evaluate_evaluation_gate(invented_suite, policy)

    inverted_rule = replace(policy.rules[0], comparator="maximum")
    invented_policy = replace(
        policy,
        rules=(inverted_rule, *policy.rules[1:]),
        policy_fingerprint="",
    )
    invented_policy = replace(
        invented_policy,
        policy_fingerprint=fingerprint_document(invented_policy._body()),
    )
    assert fingerprint_document(invented_policy._body()) == invented_policy.policy_fingerprint
    with pytest.raises(RuntimeEvaluationError, match="policy instance is not authenticated"):
        evaluate_evaluation_gate(suite, invented_policy)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update(source_revision="A" * 40), "source_revision"),
        (lambda value: value.update(status="failed"), "status differs"),
        (lambda value: value["checks"][0].update(direction="lower"), "direction"),
        (lambda value: value["checks"][0].update(passed=False), "decision differs"),
        (lambda value: value["checks"][0].update(baseline=0.5), "must not declare a baseline"),
        (lambda value: value["checks"][0].update(check_id="regression_001"), "differs from kind"),
    ],
)
def test_gate_result_parser_recomputes_semantics(mutation: Any, message: str) -> None:
    result = evaluate_evaluation_gate(
        _suite(), parse_evaluation_gate_policy(_policy_document())
    ).as_dict()
    mutation(result)
    _resign(result, "result_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match=message):
        parse_evaluation_gate_result(result)


def test_gate_result_fingerprint_and_file_boundaries(tmp_path: Path) -> None:
    result = evaluate_evaluation_gate(
        _suite(), parse_evaluation_gate_policy(_policy_document())
    ).as_dict()
    result["result_fingerprint"] = "sha256:" + "f" * 64
    with pytest.raises(RuntimeEvaluationError, match="fingerprint"):
        parse_evaluation_gate_result(result)

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{", encoding="utf-8")
    with pytest.raises(RuntimeEvaluationError, match="UTF-8 JSON"):
        load_evaluation_gate_policy(malformed)
    fifo = tmp_path / "policy.fifo"
    os.mkfifo(fifo)
    with pytest.raises(RuntimeEvaluationIOError, match="not a regular file"):
        load_evaluation_gate_policy(fifo)
    with pytest.raises(RuntimeEvaluationIOError, match="cannot read"):
        load_evaluation_gate_result(tmp_path / "missing.json")


def test_policy_and_result_closed_contract_boundaries() -> None:
    empty = _policy_document(rules=[])
    with pytest.raises(RuntimeEvaluationError, match="must not be empty"):
        parse_evaluation_gate_policy(empty)

    unsorted_regressions = _policy_document(
        regressions=[
            {
                "treatment": "rule-reasoning",
                "baseline_treatment": "snapshot-exact",
                "metric": "unsupported_claim_rate",
                "maximum_regression": 0.1,
                "enforcement": "advisory",
            },
            {
                "treatment": "rule-reasoning",
                "baseline_treatment": "snapshot-exact",
                "metric": "citation_integrity_rate",
                "maximum_regression": 0.1,
                "enforcement": "advisory",
            },
        ]
    )
    with pytest.raises(RuntimeEvaluationError, match="regressions must be sorted"):
        parse_evaluation_gate_policy(unsorted_regressions)

    fingerprint = _policy_document()
    fingerprint["policy_fingerprint"] = "sha256:" + "f" * 64
    with pytest.raises(RuntimeEvaluationError, match="fingerprint"):
        parse_evaluation_gate_policy(fingerprint)

    bad_comparator = _policy_document()
    bad_comparator["rules"][0]["comparator"] = "invented"
    _resign(bad_comparator, "policy_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match="comparator is invalid"):
        parse_evaluation_gate_policy(bad_comparator)

    bad_enforcement = _policy_document()
    bad_enforcement["rules"][0]["enforcement"] = "invented"
    _resign(bad_enforcement, "policy_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match="enforcement"):
        parse_evaluation_gate_policy(bad_enforcement)

    with pytest.raises(RuntimeEvaluationError, match="must be an object"):
        parse_evaluation_gate_policy([])
    missing = _policy_document()
    del missing["suite_id"]
    with pytest.raises(RuntimeEvaluationError, match="closed contract"):
        parse_evaluation_gate_policy(missing)

    result = evaluate_evaluation_gate(
        _suite(), parse_evaluation_gate_policy(_policy_document())
    ).as_dict()
    result["schema_version"] = "v2"
    _resign(result, "result_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match="schema_version"):
        parse_evaluation_gate_result(result)

    result = evaluate_evaluation_gate(
        _suite(), parse_evaluation_gate_policy(_policy_document())
    ).as_dict()
    result["checks"] = []
    _resign(result, "result_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match="non-empty"):
        parse_evaluation_gate_result(result)

    result = evaluate_evaluation_gate(
        _suite(), parse_evaluation_gate_policy(_policy_document())
    ).as_dict()
    result["status"] = "invented"
    _resign(result, "result_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match="status is invalid"):
        parse_evaluation_gate_result(result)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("kind", "invented", "kind is invalid"),
        ("passed", 1, "must be a boolean"),
        ("enforcement", "invented", "is invalid"),
        ("actual", 1.1, "between 0 and 1"),
        ("threshold", -0.1, "between 0 and 1"),
        ("threshold", -0.0, "finite"),
    ],
)
def test_gate_check_rejects_invalid_scalar_boundaries(
    field: str, value: object, message: str
) -> None:
    result = evaluate_evaluation_gate(
        _suite(), parse_evaluation_gate_policy(_policy_document())
    ).as_dict()
    checks = cast(list[dict[str, object]], result["checks"])
    checks[0][field] = value
    _resign(result, "result_fingerprint")
    with pytest.raises(RuntimeEvaluationError, match=message):
        parse_evaluation_gate_result(result)


def test_gate_file_size_and_symlink_output_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(canonical_json(_policy_document()), encoding="utf-8")
    monkeypatch.setattr(gates, "_MAX_POLICY_BYTES", 1)
    with pytest.raises(RuntimeEvaluationError, match="exceeds"):
        load_evaluation_gate_policy(policy_path)

    result = evaluate_evaluation_gate(_suite(), parse_evaluation_gate_policy(_policy_document()))
    monkeypatch.setattr(gates, "_MAX_RESULT_BYTES", 1)
    with pytest.raises(RuntimeEvaluationError, match="exceeds"):
        publish_evaluation_gate_result(result, tmp_path / "too-large.json")
    real_parent = tmp_path / "real"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(RuntimeEvaluationIOError, match="ancestor must not be a symlink"):
        publish_evaluation_gate_result(result, linked_parent / "result.json")


def test_policy_object_accessors_are_stable() -> None:
    policy: EvaluationGatePolicy = parse_evaluation_gate_policy(_policy_document())
    assert policy.as_dict()["policy_fingerprint"] == policy.policy_fingerprint
