"""Ordered runtime evaluation suites and authenticated report publication."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Final, cast

from praxisledger.evaluation import (
    REPORT_SCHEMA_VERSION,
    REPORT_SCHEMA_VERSION_V2,
    CaseAssessment,
    ClaimAssessment,
    EvaluationCase,
    EvaluationCorpus,
    EvaluationMetrics,
    EvaluationReport,
    EvaluationRun,
    EvaluationTask,
    ReportProvenance,
    build_evaluation_report,
    canonical_json,
    fingerprint_document,
    normalized_match,
    parse_evaluation_report,
    run_evaluation_adapter,
)
from praxisledger.evaluation_adapters import (
    ADAPTER_VERSION,
    ADAPTER_VERSION_V1,
    PROFILE_SCHEMA_VERSION,
    TREATMENTS,
    RuntimeCaseIdentity,
    RuntimeEvaluationAdapter,
    RuntimeEvaluationError,
    RuntimeEvaluationIOError,
    RuntimeEvaluationProfile,
    TreatmentName,
)
from praxisledger.reasoning import (
    REASON_POLICY_SCHEMA_VERSION,
    REASON_RESULT_SCHEMA_VERSION,
    ReasonResult,
)

SUITE_SCHEMA_VERSION: Final = "praxisledger.evaluation_suite/v1"
_SOURCE_REVISION = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_MAX_REPORT_BYTES: Final = 16 * 1024 * 1024
_MAX_SUITE_BYTES: Final = 4 * 1024 * 1024
_MAX_OUTPUT_BYTES: Final = 128 * 1024 * 1024
_MAX_COMMANDS: Final = 100
_AUTHENTICATED_SUITE: Final = object()
_AT_FDCWD: Final = -100
_RENAME_NOREPLACE: Final = 1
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


@dataclass(frozen=True, slots=True)
class MetricDelta:
    """One explicit current-minus-previous metric delta and interpretation."""

    metric: str
    direction: str
    previous: float | None
    current: float | None
    delta: float | None
    disposition: str

    def as_dict(self) -> dict[str, object]:
        return {
            "current": self.current,
            "delta": self.delta,
            "direction": self.direction,
            "disposition": self.disposition,
            "metric": self.metric,
            "previous": self.previous,
        }


@dataclass(frozen=True, slots=True)
class SuiteReport:
    """One ordered report receipt embedded in the suite."""

    treatment: str
    adapter_version: str
    file_name: str
    file_digest: str
    report_fingerprint: str
    metrics_json: str
    deltas: tuple[MetricDelta, ...]

    def metrics(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(self.metrics_json))

    def as_dict(self) -> dict[str, object]:
        return {
            "adapter_version": self.adapter_version,
            "deltas_from_previous": [item.as_dict() for item in self.deltas],
            "file_digest": self.file_digest,
            "file_name": self.file_name,
            "metrics": self.metrics(),
            "report_fingerprint": self.report_fingerprint,
            "treatment": self.treatment,
        }


@dataclass(frozen=True, slots=True)
class EvaluationSuite:
    """Authenticated ordered treatment suite over one exact corpus and source revision."""

    suite_id: str
    source_revision: str
    corpus_id: str
    corpus_digest: str
    corpus_file_digest: str
    runtime_profile_id: str
    runtime_profile_fingerprint: str
    schema_versions: tuple[tuple[str, str], ...]
    environment: tuple[tuple[str, str], ...]
    commands: tuple[tuple[str, ...], ...]
    runtime_cases: tuple[RuntimeCaseIdentity, ...]
    reports: tuple[SuiteReport, ...]
    suite_fingerprint: str
    _authentication: object | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )

    def _body(self) -> dict[str, object]:
        return {
            "commands": [list(command) for command in self.commands],
            "corpus_digest": self.corpus_digest,
            "corpus_file_digest": self.corpus_file_digest,
            "corpus_id": self.corpus_id,
            "environment": dict(self.environment),
            "reports": [report.as_dict() for report in self.reports],
            "runtime_cases": [case.as_dict() for case in self.runtime_cases],
            "runtime_profile": {
                "fingerprint": self.runtime_profile_fingerprint,
                "id": self.runtime_profile_id,
            },
            "schema_version": SUITE_SCHEMA_VERSION,
            "schema_versions": dict(self.schema_versions),
            "source_revision": self.source_revision,
            "suite_id": self.suite_id,
        }

    def as_dict(self) -> dict[str, object]:
        document = self._body()
        document["suite_fingerprint"] = self.suite_fingerprint
        return document

    def to_json(self) -> str:
        return canonical_json(self.as_dict())

    def _is_parser_authenticated(self) -> bool:
        return self._authentication is _AUTHENTICATED_SUITE


def _mark_evaluation_suite_authenticated(suite: EvaluationSuite) -> EvaluationSuite:
    object.__setattr__(suite, "_authentication", _AUTHENTICATED_SUITE)
    return suite


def _require_profile_corpus_binding(
    corpus: EvaluationCorpus, profile: RuntimeEvaluationProfile
) -> None:
    if not isinstance(corpus, EvaluationCorpus):
        raise RuntimeEvaluationError("runtime suite corpus must be an EvaluationCorpus")
    if not isinstance(profile, RuntimeEvaluationProfile):
        raise RuntimeEvaluationError("runtime suite profile must be a RuntimeEvaluationProfile")
    if profile.corpus_id != corpus.corpus_id or profile.corpus_digest != corpus.digest:
        raise RuntimeEvaluationError("runtime profile corpus identity differs from supplied corpus")


def file_digest(path: str | Path, *, maximum: int) -> str:
    """Return a bounded SHA-256 digest over exact file bytes."""

    source = Path(path)
    payload = _read_regular_file(source, maximum, "evaluation file")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def run_runtime_evaluation_suite(
    corpus: EvaluationCorpus,
    profile: RuntimeEvaluationProfile,
    *,
    source_revision: str,
    corpus_file_digest: str,
    application_root: str | Path,
    output_directory: str | Path,
    commands: Sequence[Sequence[str]],
    clock_ns_factory: Callable[[str], Callable[[], int]] | None = None,
) -> EvaluationSuite:
    """Run all treatments in fixed order and publish reports plus suite once."""

    _require_profile_corpus_binding(corpus, profile)
    if _SOURCE_REVISION.fullmatch(source_revision) is None:
        raise RuntimeEvaluationError("source_revision must be a 40-character lowercase git SHA")
    if _DIGEST.fullmatch(corpus_file_digest) is None:
        raise RuntimeEvaluationError("corpus_file_digest must be a sha256 digest")
    frozen_commands = _freeze_commands(commands)
    output = Path(output_directory)
    if output.exists() or output.is_symlink():
        raise RuntimeEvaluationIOError(f"evaluation output directory already exists: {output}")
    application = Path(application_root)
    if application.exists() or application.is_symlink():
        raise RuntimeEvaluationIOError(f"evaluation application root already exists: {application}")
    application.mkdir(parents=True)
    report_documents: dict[str, dict[str, object]] = {}
    reports: list[EvaluationReport] = []
    report_versions: dict[str, str] = {}
    baseline_identities: tuple[RuntimeCaseIdentity, ...] | None = None
    final_identities: tuple[RuntimeCaseIdentity, ...] | None = None
    environment = _environment(profile, corpus_file_digest)
    tasks = _gold_free_tasks(corpus)
    try:
        for treatment_text in TREATMENTS:
            treatment = cast(TreatmentName, treatment_text)
            with RuntimeEvaluationAdapter(
                tasks,
                profile,
                treatment,
                application / treatment,
            ) as adapter:
                clock = None if clock_ns_factory is None else clock_ns_factory(treatment)
                run = (
                    run_evaluation_adapter(corpus, adapter)
                    if clock is None
                    else run_evaluation_adapter(corpus, adapter, clock_ns=clock)
                )
                identities = adapter.identities()
                if baseline_identities is None:
                    baseline_identities = identities
                else:
                    _require_shared_prepared_identity(baseline_identities, identities)
                if treatment == "rule-reasoning":
                    final_identities = identities
                assessments = _assess_run(corpus, run, adapter)
                report_environment = dict(environment)
                report_environment.update(_identity_environment(identities))
                provenance = ReportProvenance.create(
                    source_revision=source_revision,
                    schema_versions=_report_schema_versions(),
                    policy_version=profile.profile_fingerprint,
                    adapter_versions={adapter.name: adapter.version},
                    environment=report_environment,
                    commands=frozen_commands,
                    seed=None,
                )
                report = build_evaluation_report(
                    corpus,
                    run,
                    assessments,
                    provenance,
                    k=10,
                    include_calibration=False,
                    report_schema_version=REPORT_SCHEMA_VERSION_V2,
                )
                reports.append(report)
                report_documents[treatment] = report.as_dict()
                report_versions[treatment] = adapter.version
        if baseline_identities is None or final_identities is None:
            raise RuntimeEvaluationError("runtime suite did not execute every treatment")
        merged_identities = tuple(
            RuntimeCaseIdentity(
                case_id=base.case_id,
                ledger_revision=base.ledger_revision,
                index_fingerprint=base.index_fingerprint,
                graph_fingerprint=base.graph_fingerprint,
                reason_plan_fingerprint=final.reason_plan_fingerprint,
                reason_result_fingerprint=final.reason_result_fingerprint,
            )
            for base, final in zip(baseline_identities, final_identities, strict=True)
        )
        payloads = {
            f"{treatment}.json": (canonical_json(report_documents[treatment]) + "\n").encode(
                "utf-8"
            )
            for treatment in TREATMENTS
        }
        suite_reports: list[SuiteReport] = []
        previous_metrics: EvaluationMetrics | None = None
        for treatment, report in zip(TREATMENTS, reports, strict=True):
            name = f"{treatment}.json"
            payload = payloads[name]
            suite_reports.append(
                SuiteReport(
                    treatment=treatment,
                    adapter_version=report_versions[treatment],
                    file_name=name,
                    file_digest=f"sha256:{hashlib.sha256(payload).hexdigest()}",
                    report_fingerprint=report.report_fingerprint,
                    metrics_json=canonical_json(report.metrics.as_dict()),
                    deltas=(
                        ()
                        if previous_metrics is None
                        else _metric_deltas(previous_metrics, report.metrics)
                    ),
                )
            )
            previous_metrics = report.metrics
        provisional = EvaluationSuite(
            suite_id="alpha-runtime-v2",
            source_revision=source_revision,
            corpus_id=corpus.corpus_id,
            corpus_digest=corpus.digest,
            corpus_file_digest=corpus_file_digest,
            runtime_profile_id=profile.profile_id,
            runtime_profile_fingerprint=profile.profile_fingerprint,
            schema_versions=tuple(sorted(_suite_schema_versions().items())),
            environment=tuple(sorted(environment.items())),
            commands=frozen_commands,
            runtime_cases=merged_identities,
            reports=tuple(suite_reports),
            suite_fingerprint="",
        )
        suite = EvaluationSuite(
            suite_id=provisional.suite_id,
            source_revision=provisional.source_revision,
            corpus_id=provisional.corpus_id,
            corpus_digest=provisional.corpus_digest,
            corpus_file_digest=provisional.corpus_file_digest,
            runtime_profile_id=provisional.runtime_profile_id,
            runtime_profile_fingerprint=provisional.runtime_profile_fingerprint,
            schema_versions=provisional.schema_versions,
            environment=provisional.environment,
            commands=provisional.commands,
            runtime_cases=provisional.runtime_cases,
            reports=provisional.reports,
            suite_fingerprint=fingerprint_document(provisional._body()),
        )
        payloads["suite.json"] = (suite.to_json() + "\n").encode("utf-8")
        _publish_directory(output, payloads)
        return _mark_evaluation_suite_authenticated(suite)
    finally:
        shutil.rmtree(application, ignore_errors=True)


def load_evaluation_suite(
    path: str | Path,
    corpus: EvaluationCorpus,
    reports_directory: str | Path | None = None,
    *,
    corpus_file_digest: str | None = None,
    runtime_profile: RuntimeEvaluationProfile | None = None,
) -> EvaluationSuite:
    """Load and authenticate one bounded suite and every referenced report."""

    source = Path(path)
    document = _load_json(source, _MAX_SUITE_BYTES, "evaluation suite")
    directory = source.parent if reports_directory is None else Path(reports_directory)
    suite = parse_evaluation_suite(document, corpus, directory)
    if corpus_file_digest is not None and suite.corpus_file_digest != corpus_file_digest:
        raise RuntimeEvaluationError("suite physical corpus digest differs from supplied corpus")
    if runtime_profile is not None:
        _require_profile_corpus_binding(corpus, runtime_profile)
        if (
            suite.runtime_profile_id != runtime_profile.profile_id
            or suite.runtime_profile_fingerprint != runtime_profile.profile_fingerprint
        ):
            raise RuntimeEvaluationError("suite runtime profile differs from supplied profile")
    return suite


def parse_evaluation_suite(
    document: object, corpus: EvaluationCorpus, reports_directory: str | Path
) -> EvaluationSuite:
    """Authenticate suite structure, reports, metrics, deltas, and identities."""

    root = _object(document, "suite")
    required = {
        "schema_version",
        "suite_id",
        "source_revision",
        "corpus_id",
        "corpus_digest",
        "corpus_file_digest",
        "runtime_profile",
        "schema_versions",
        "environment",
        "commands",
        "runtime_cases",
        "reports",
        "suite_fingerprint",
    }
    _keys(root, required, "suite")
    if root["schema_version"] != SUITE_SCHEMA_VERSION:
        raise RuntimeEvaluationError(f"suite.schema_version must be {SUITE_SCHEMA_VERSION!r}")
    suite_id = _pattern(root["suite_id"], _ID, "suite.suite_id")
    if suite_id == "alpha-runtime-v1":
        report_schema_version = REPORT_SCHEMA_VERSION
        adapter_contract_version = ADAPTER_VERSION_V1
    elif suite_id == "alpha-runtime-v2":
        report_schema_version = REPORT_SCHEMA_VERSION_V2
        adapter_contract_version = ADAPTER_VERSION
    else:
        raise RuntimeEvaluationError("suite.suite_id is not a supported runtime suite")
    if root["corpus_id"] != corpus.corpus_id or root["corpus_digest"] != corpus.digest:
        raise RuntimeEvaluationError("suite corpus identity does not match supplied corpus")
    source_revision = _pattern(root["source_revision"], _SOURCE_REVISION, "suite.source_revision")
    corpus_file = _pattern(root["corpus_file_digest"], _DIGEST, "suite.corpus_file_digest")
    profile = _object(root["runtime_profile"], "suite.runtime_profile")
    _keys(profile, {"id", "fingerprint"}, "suite.runtime_profile")
    profile_id = _pattern(profile["id"], _ID, "suite.runtime_profile.id")
    profile_fingerprint = _pattern(
        profile["fingerprint"], _DIGEST, "suite.runtime_profile.fingerprint"
    )
    schemas = _string_map(root["schema_versions"], "suite.schema_versions")
    if schemas != _suite_schema_versions(report_schema_version):
        raise RuntimeEvaluationError("suite schema versions differ from its runtime suite")
    environment = _string_map(root["environment"], "suite.environment")
    if set(environment) != {
        "corpus_file_digest",
        "platform",
        "python",
        "runtime_profile_fingerprint",
        "sqlite",
        "sqlite_schema",
    }:
        raise RuntimeEvaluationError("suite environment fields differ from the v1 contract")
    if (
        environment["corpus_file_digest"] != corpus_file
        or environment["runtime_profile_fingerprint"] != profile_fingerprint
        or environment["sqlite_schema"] != "6"
    ):
        raise RuntimeEvaluationError("suite environment identity fields do not match the suite")
    commands = _parse_commands(root["commands"], "suite.commands")
    runtime_cases = _parse_runtime_cases(root["runtime_cases"], corpus)
    report_values = _array(root["reports"], "suite.reports", len(TREATMENTS))
    if len(report_values) != len(TREATMENTS):
        raise RuntimeEvaluationError("suite.reports must contain every treatment")
    parsed_reports: list[SuiteReport] = []
    previous_metrics: EvaluationMetrics | None = None
    directory = Path(reports_directory)
    for index, (expected_treatment, raw) in enumerate(zip(TREATMENTS, report_values, strict=True)):
        item = _object(raw, f"suite.reports[{index}]")
        _keys(
            item,
            {
                "treatment",
                "adapter_version",
                "file_name",
                "file_digest",
                "report_fingerprint",
                "metrics",
                "deltas_from_previous",
            },
            f"suite.reports[{index}]",
        )
        if item["treatment"] != expected_treatment:
            raise RuntimeEvaluationError("suite report treatment order is invalid")
        file_name = _safe_file_name(item["file_name"], f"suite.reports[{index}].file_name")
        expected_file = f"{expected_treatment}.json"
        if file_name != expected_file:
            raise RuntimeEvaluationError("suite report file name does not match treatment")
        report_path = directory / file_name
        actual_file_digest = file_digest(report_path, maximum=_MAX_REPORT_BYTES)
        declared_file_digest = _pattern(
            item["file_digest"], _DIGEST, f"suite.reports[{index}].file_digest"
        )
        if actual_file_digest != declared_file_digest:
            raise RuntimeEvaluationError(f"suite report bytes differ for {expected_treatment}")
        report_document = _load_json(report_path, _MAX_REPORT_BYTES, "evaluation report")
        report = parse_evaluation_report(report_document, corpus)
        if report.adapter_name != expected_treatment:
            raise RuntimeEvaluationError("suite report adapter name differs from treatment")
        if report.adapter_version != item["adapter_version"]:
            raise RuntimeEvaluationError("suite report adapter version differs")
        if report.provenance.source_revision != source_revision:
            raise RuntimeEvaluationError("suite reports do not share source revision")
        expected_adapter_version = (
            f"{adapter_contract_version}+{profile_fingerprint.removeprefix('sha256:')[:16]}"
        )
        if report.adapter_version != expected_adapter_version:
            raise RuntimeEvaluationError(
                "suite report adapter version differs from runtime profile"
            )
        if report.provenance.schema_versions != tuple(
            sorted(_report_schema_versions(report_schema_version).items())
        ):
            raise RuntimeEvaluationError("suite report schema versions differ")
        if report.provenance.policy_version != profile_fingerprint:
            raise RuntimeEvaluationError("suite report policy version differs from runtime profile")
        if report.provenance.adapter_versions != ((expected_treatment, report.adapter_version),):
            raise RuntimeEvaluationError("suite report adapter provenance differs")
        if report.provenance.commands != commands:
            raise RuntimeEvaluationError("suite report commands differ from suite commands")
        expected_identities = tuple(
            RuntimeCaseIdentity(
                case_id=identity.case_id,
                ledger_revision=identity.ledger_revision,
                index_fingerprint=identity.index_fingerprint,
                graph_fingerprint=identity.graph_fingerprint,
                reason_plan_fingerprint=(
                    identity.reason_plan_fingerprint
                    if expected_treatment == "rule-reasoning"
                    else None
                ),
                reason_result_fingerprint=(
                    identity.reason_result_fingerprint
                    if expected_treatment == "rule-reasoning"
                    else None
                ),
            )
            for identity in runtime_cases
        )
        expected_report_environment = dict(environment)
        expected_report_environment.update(_identity_environment(expected_identities))
        if report.provenance.environment != tuple(sorted(expected_report_environment.items())):
            raise RuntimeEvaluationError("suite report runtime identities differ from suite")
        if report.provenance.seed is not None:
            raise RuntimeEvaluationError("v1 runtime suite reports must not declare a seed")
        if report.report_fingerprint != item["report_fingerprint"]:
            raise RuntimeEvaluationError("suite report fingerprint differs")
        if canonical_json(report.metrics.as_dict()) != canonical_json(item["metrics"]):
            raise RuntimeEvaluationError("suite report metrics differ from report body")
        expected_deltas = (
            () if previous_metrics is None else _metric_deltas(previous_metrics, report.metrics)
        )
        supplied_deltas = _parse_metric_deltas(
            item["deltas_from_previous"], f"suite.reports[{index}].deltas_from_previous"
        )
        if supplied_deltas != expected_deltas:
            raise RuntimeEvaluationError("suite metric deltas do not match report metrics")
        parsed_reports.append(
            SuiteReport(
                treatment=expected_treatment,
                adapter_version=report.adapter_version,
                file_name=file_name,
                file_digest=declared_file_digest,
                report_fingerprint=report.report_fingerprint,
                metrics_json=canonical_json(report.metrics.as_dict()),
                deltas=supplied_deltas,
            )
        )
        previous_metrics = report.metrics
    supplied_fingerprint = _pattern(root["suite_fingerprint"], _DIGEST, "suite.suite_fingerprint")
    body = dict(root)
    del body["suite_fingerprint"]
    if fingerprint_document(body) != supplied_fingerprint:
        raise RuntimeEvaluationError("suite fingerprint does not match its body")
    suite = EvaluationSuite(
        suite_id=suite_id,
        source_revision=source_revision,
        corpus_id=corpus.corpus_id,
        corpus_digest=corpus.digest,
        corpus_file_digest=corpus_file,
        runtime_profile_id=profile_id,
        runtime_profile_fingerprint=profile_fingerprint,
        schema_versions=tuple(sorted(schemas.items())),
        environment=tuple(sorted(environment.items())),
        commands=commands,
        runtime_cases=runtime_cases,
        reports=tuple(parsed_reports),
        suite_fingerprint=supplied_fingerprint,
    )
    return _mark_evaluation_suite_authenticated(suite)


def _assess_run(
    corpus: EvaluationCorpus,
    run: EvaluationRun,
    adapter: RuntimeEvaluationAdapter | None = None,
) -> tuple[CaseAssessment, ...]:
    """Assess outputs only after execution, structurally for authenticated v2 reasoning."""

    result_by_case = {item.result.case_id: item.result for item in run.measured_results}
    values: list[CaseAssessment] = []
    for case in corpus.cases:
        result = result_by_case[case.case_id]
        expected = set(case.expected_evidence_ids)
        retrieved = set(result.retrieved_evidence_ids)
        cited = set(result.cited_evidence_ids)
        disposition_correct = result.answer_status in case.allowed_statuses
        evidence_correct = expected <= retrieved
        citations_support = (
            cited <= retrieved
            and cited <= set(case.snapshot_evidence_ids)
            and (not case.required_citations or expected <= cited)
        )
        literal_answer_correct = (
            result.answer_status == "answered"
            and case.expected_answer_text is not None
            and normalized_match(result.answer_text, case.expected_answer_text) == 1.0
        )
        structural_answer_support = literal_answer_correct
        structural_outcome = literal_answer_correct
        if adapter is not None and adapter.treatment == "rule-reasoning":
            evidence = adapter.reason_evidence(case.case_id)
            if evidence.case_result != result:
                raise RuntimeEvaluationError(
                    f"case {case.case_id!r} result differs from authenticated reasoning projection"
                )
            structural_answer_support, structural_outcome = _assess_reason_result(
                case,
                evidence.reason_result,
                expected=expected,
                retrieved=retrieved,
                cited=cited,
            )
        if result.answer_status == "answered":
            outcome_correct = (
                disposition_correct
                and evidence_correct
                and citations_support
                and structural_outcome
            )
        else:
            outcome_correct = (
                disposition_correct
                and evidence_correct
                and (
                    structural_outcome
                    if adapter is not None and adapter.treatment == "rule-reasoning"
                    else result.abstention_reason in case.allowed_abstention_reasons
                )
            )
        claim = None
        if result.answer_status == "answered":
            claim = ClaimAssessment(
                claim_id=f"claim_{case.case_id.removeprefix('case_')}",
                claim_text=result.answer_text,
                supported=structural_answer_support and evidence_correct and citations_support,
            )
        values.append(
            CaseAssessment(
                case_id=case.case_id,
                claim=claim,
                temporal_correct=(outcome_correct if case.evaluate_temporal_correctness else None),
                contradiction_correct=(
                    outcome_correct if case.evaluate_contradiction_correctness else None
                ),
                correct=(None if adapter is None else outcome_correct),
            )
        )
    return tuple(values)


def _assess_reason_result(
    case: EvaluationCase,
    reason: ReasonResult,
    *,
    expected: set[str],
    retrieved: set[str],
    cited: set[str],
) -> tuple[bool, bool]:
    """Return complete-answer support and outcome correctness from replayed structure."""

    if reason.policy.result_schema_version != REASON_RESULT_SCHEMA_VERSION:
        raise RuntimeEvaluationError("rule reasoning assessment requires reason-result/v2")
    basis = reason.answer_basis
    if basis is None:
        raise RuntimeEvaluationError("rule reasoning result has no structural answer basis")
    case_kind = case.case_kind
    query_class = case.query_class
    expected_code = {
        ("abstention", "capability_synthesis"): "abstained_low_confidence",
        ("abstention", "contradiction_supersession"): "abstained_active_conflict",
        ("abstention", "temporal_state"): "abstained_temporal_absence",
        ("contradiction", "contradiction_supersession"): "answered_supersession",
        ("negative", "fact_recovery"): "no_evidence",
        ("positive", "capability_synthesis"): "answered_claims",
        ("positive", "fact_recovery"): "answered_claims",
        ("temporal", "temporal_state"): "answered_temporal_claims",
    }.get((case_kind, query_class))
    if expected_code is None:
        raise RuntimeEvaluationError(f"case {case.case_id!r} has no structural outcome policy")

    source_claims = {cast(str, claim["claim_id"]): claim for claim in reason.source_claims}
    source_claim_ids = set(source_claims)
    answer = reason.answer
    answer_citations = {
        f"{event_id}#{observation_id}" for event_id, observation_id, _ in answer.citations
    }
    projected_answer_citations = answer_citations & set(case.snapshot_evidence_ids)
    claim_references: set[str] = set()
    for claim in source_claims.values():
        for reference in cast(list[dict[str, object]], claim["evidence_refs"]):
            claim_references.add(
                f"{cast(str, reference['event_id'])}#{cast(str, reference['observation_id'])}"
            )

    projection_is_bound = (
        projected_answer_citations == cited
        and cited <= retrieved
        and tuple(sorted(source_claim_ids)) == basis.source_claim_ids
        and (
            set(answer.derived_claim_ids) == source_claim_ids
            if answer.status == "answered"
            else not answer.derived_claim_ids
        )
    )
    code_is_correct = basis.outcome_code == expected_code
    status_by_code = (
        "answered"
        if basis.outcome_code.startswith("answered_")
        else "no_evidence"
        if basis.outcome_code == "no_evidence"
        else "abstained"
    )
    disposition_is_bound = answer.status == status_by_code

    condition_is_present = False
    if basis.outcome_code == "abstained_low_confidence":
        threshold = reason.request.query.minimum_confidence
        condition_is_present = bool(
            threshold is not None
            and source_claims
            and min(float(claim["confidence"]) for claim in source_claims.values()) < threshold
        )
    elif basis.outcome_code == "abstained_active_conflict":
        condition_is_present = bool(reason.active_conflicts and source_claims)
    elif basis.outcome_code == "abstained_temporal_absence":
        condition_is_present = bool(
            not source_claims
            and reason.request.query.as_of is not None
            and _reason_has_temporal_candidates(reason)
        )
    elif basis.outcome_code == "no_evidence":
        condition_is_present = not source_claims and not reason.selected_evidence
    elif basis.outcome_code == "answered_supersession":
        condition_is_present = bool(
            len(basis.lifecycle_resolutions) == 1
            and len(source_claims) == 2
            and expected <= claim_references
            and expected <= answer_citations
            and not reason.active_conflicts
        )
    elif basis.outcome_code == "answered_temporal_claims":
        as_of = reason.request.query.as_of
        condition_is_present = bool(
            as_of
            and source_claims
            and answer.text.startswith(f"At {as_of}, ")
            and expected <= claim_references
            and expected <= answer_citations
            and not reason.active_conflicts
        )
    elif basis.outcome_code == "answered_claims":
        condition_is_present = bool(
            source_claims
            and expected <= claim_references
            and expected <= answer_citations
            and not reason.active_conflicts
        )

    supported = bool(
        answer.status == "answered"
        and projection_is_bound
        and expected <= claim_references
        and expected <= answer_citations
    )
    correct = bool(
        code_is_correct and disposition_is_bound and projection_is_bound and condition_is_present
    )
    return supported, correct


def _reason_has_temporal_candidates(reason: ReasonResult) -> bool:
    if reason.retrieval_result_json is not None:
        retrieval = cast(dict[str, object], json.loads(reason.retrieval_result_json))
        if cast(list[object], retrieval["hits"]):
            return True
    if reason.traversal_result_json is not None:
        traversal = cast(dict[str, object], json.loads(reason.traversal_result_json))
        return bool(cast(list[object], traversal["claims"]))
    return False


def _gold_free_tasks(corpus: EvaluationCorpus) -> tuple[EvaluationTask, ...]:
    return tuple(
        EvaluationTask(
            case_id=case.case_id,
            query_id=case.query_id,
            query_class=case.query_class,
            query_document_json=case.query_document_json,
            snapshot_document_json=case.snapshot_document_json,
            snapshot_digest=case.snapshot_digest,
        )
        for case in corpus.cases
    )


def _metric_values(metrics: EvaluationMetrics) -> dict[str, float | None]:
    return {
        "abstention_correctness_rate": metrics.abstention_correctness_rate,
        "brier_score": metrics.brier_score,
        "citation_integrity_rate": metrics.citation_integrity_rate,
        "confidence_accuracy_gap": metrics.confidence_accuracy_gap,
        "contradiction_correctness_rate": metrics.contradiction_correctness_rate,
        "evidence_precision_at_k": metrics.evidence_precision_at_k,
        "evidence_recall_at_k": metrics.evidence_recall_at_k,
        "exact_match_rate": metrics.exact_match_rate,
        "latency.p50_ms": metrics.latency.p50_ms,
        "latency.p95_ms": metrics.latency.p95_ms,
        "normalized_match_rate": metrics.normalized_match_rate,
        "temporal_correctness_rate": metrics.temporal_correctness_rate,
        "unsupported_claim_rate": metrics.unsupported_claim_rate,
    }


def _metric_deltas(
    previous: EvaluationMetrics, current: EvaluationMetrics
) -> tuple[MetricDelta, ...]:
    previous_values = _metric_values(previous)
    current_values = _metric_values(current)
    values: list[MetricDelta] = []
    for metric in sorted(_METRIC_DIRECTIONS):
        before = previous_values[metric]
        after = current_values[metric]
        direction = _METRIC_DIRECTIONS[metric]
        if before is None or after is None:
            delta = None
            disposition = "unavailable"
        else:
            delta = after - before
            if delta == 0:
                disposition = "unchanged"
            elif (direction == "higher" and delta > 0) or (direction == "lower" and delta < 0):
                disposition = "gain"
            else:
                disposition = "regression"
        values.append(MetricDelta(metric, direction, before, after, delta, disposition))
    return tuple(values)


def _parse_metric_deltas(value: object, path: str) -> tuple[MetricDelta, ...]:
    documents = _array(value, path, len(_METRIC_DIRECTIONS))
    values: list[MetricDelta] = []
    for index, raw in enumerate(documents):
        item = _object(raw, f"{path}[{index}]")
        _keys(
            item,
            {"metric", "direction", "previous", "current", "delta", "disposition"},
            f"{path}[{index}]",
        )
        metric = _string(item["metric"], f"{path}[{index}].metric", 100)
        direction = _string(item["direction"], f"{path}[{index}].direction", 10)
        if _METRIC_DIRECTIONS.get(metric) != direction:
            raise RuntimeEvaluationError(f"{path}[{index}] metric direction is invalid")
        previous = _optional_number(item["previous"], f"{path}[{index}].previous")
        current = _optional_number(item["current"], f"{path}[{index}].current")
        delta = _optional_number(item["delta"], f"{path}[{index}].delta")
        disposition = _string(item["disposition"], f"{path}[{index}].disposition", 20)
        if disposition not in {"gain", "regression", "unchanged", "unavailable"}:
            raise RuntimeEvaluationError(f"{path}[{index}].disposition is invalid")
        values.append(MetricDelta(metric, direction, previous, current, delta, disposition))
    if tuple(item.metric for item in values) != tuple(sorted(item.metric for item in values)):
        raise RuntimeEvaluationError(f"{path} must use canonical metric order")
    return tuple(values)


def _environment(profile: RuntimeEvaluationProfile, corpus_file_digest: str) -> dict[str, str]:
    return {
        "corpus_file_digest": corpus_file_digest,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "runtime_profile_fingerprint": profile.profile_fingerprint,
        "sqlite": sqlite3.sqlite_version,
        "sqlite_schema": "6",
    }


def _identity_environment(
    identities: Sequence[RuntimeCaseIdentity],
) -> dict[str, str]:
    values: dict[str, str] = {}
    for identity in identities:
        prefix = f"runtime_case.{identity.case_id}"
        values[f"{prefix}.ledger_revision"] = identity.ledger_revision
        values[f"{prefix}.index_fingerprint"] = identity.index_fingerprint
        values[f"{prefix}.graph_fingerprint"] = identity.graph_fingerprint
        values[f"{prefix}.reason_plan_fingerprint"] = (
            "none" if identity.reason_plan_fingerprint is None else identity.reason_plan_fingerprint
        )
        values[f"{prefix}.reason_result_fingerprint"] = (
            "none"
            if identity.reason_result_fingerprint is None
            else identity.reason_result_fingerprint
        )
    return values


def _report_schema_versions(
    report_schema_version: str = REPORT_SCHEMA_VERSION_V2,
) -> dict[str, str]:
    values = {
        "answer": "praxisledger.answer/v1",
        "evaluation_corpus": "praxisledger.evaluation-corpus/v1",
        "evaluation_report": report_schema_version,
        "evaluation_snapshot": "praxisledger.evaluation-snapshot/v1",
        "query": "praxisledger.query/v1",
        "reason_request": "praxisledger.reason_request/v1",
        "reason_result": (
            REASON_RESULT_SCHEMA_VERSION
            if report_schema_version == REPORT_SCHEMA_VERSION_V2
            else "praxisledger.reason_result/v1"
        ),
        "retrieval_request": "praxisledger.retrieval_request/v1",
        "retrieval_result": "praxisledger.retrieval_result/v1",
        "traversal_request": "praxisledger.traversal_request/v1",
        "traversal_result": "praxisledger.traversal_result/v1",
    }
    if report_schema_version == REPORT_SCHEMA_VERSION_V2:
        values["reason_policy"] = REASON_POLICY_SCHEMA_VERSION
    elif report_schema_version != REPORT_SCHEMA_VERSION:
        raise RuntimeEvaluationError("unsupported runtime report schema version")
    return values


def _suite_schema_versions(
    report_schema_version: str = REPORT_SCHEMA_VERSION_V2,
) -> dict[str, str]:
    values = _report_schema_versions(report_schema_version)
    values.update(
        {
            "evaluation_runtime_profile": PROFILE_SCHEMA_VERSION,
            "evaluation_suite": SUITE_SCHEMA_VERSION,
        }
    )
    return values


def _require_shared_prepared_identity(
    expected: tuple[RuntimeCaseIdentity, ...], actual: tuple[RuntimeCaseIdentity, ...]
) -> None:
    left = tuple(
        (item.case_id, item.ledger_revision, item.index_fingerprint, item.graph_fingerprint)
        for item in expected
    )
    right = tuple(
        (item.case_id, item.ledger_revision, item.index_fingerprint, item.graph_fingerprint)
        for item in actual
    )
    if left != right:
        raise RuntimeEvaluationError("treatments did not use byte-equivalent prepared ledgers")


def _publish_directory(output: Path, payloads: Mapping[str, bytes]) -> None:
    if output.is_symlink() or output.exists():
        raise RuntimeEvaluationIOError(f"evaluation output directory already exists: {output}")
    parent = output.parent
    _require_no_symlink_ancestors(parent)
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise RuntimeEvaluationIOError(
            f"cannot create evaluation output parent {parent}"
        ) from error
    _require_no_symlink_ancestors(parent)
    if sum(len(payload) for payload in payloads.values()) > _MAX_OUTPUT_BYTES:
        raise RuntimeEvaluationError("evaluation output bundle exceeds the byte limit")
    validated_payloads: list[tuple[str, bytes]] = []
    for name in sorted(payloads):
        safe_name = _safe_file_name(name, "output file name")
        payload = payloads[name]
        if len(payload) > _MAX_REPORT_BYTES:
            raise RuntimeEvaluationError(f"evaluation output {safe_name} is too large")
        validated_payloads.append((safe_name, payload))

    staging: Path | None = None
    try:
        staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", suffix=".tmp", dir=parent))
    except OSError as error:
        raise RuntimeEvaluationIOError(
            f"cannot create evaluation output staging directory for {output}"
        ) from error
    try:
        for safe_name, payload in validated_payloads:
            target = staging / safe_name
            with target.open("xb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        directory = os.open(staging, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        _rename_directory_noreplace(staging, output)
        staging = None
    except RuntimeEvaluationError:
        raise
    except OSError as error:
        raise RuntimeEvaluationIOError(f"cannot publish evaluation output {output}") from error
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def _rename_directory_noreplace(source: Path, target: Path) -> None:
    """Atomically publish one staged directory without replacing any target."""

    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as error:
        raise RuntimeEvaluationIOError(
            "atomic no-replace directory publication is unavailable"
        ) from error
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    result = renameat2(
        _AT_FDCWD,
        os.fsencode(source),
        _AT_FDCWD,
        os.fsencode(target),
        _RENAME_NOREPLACE,
    )
    if result == 0:
        return
    error_number = ctypes.get_errno()
    if error_number in {errno.EEXIST, errno.ENOTEMPTY}:
        raise RuntimeEvaluationIOError(f"evaluation output directory already exists: {target}")
    raise OSError(error_number, os.strerror(error_number), target)


def _load_json(path: Path, maximum: int, label: str) -> dict[str, object]:
    payload = _read_regular_file(path, maximum, label)
    try:
        value: object = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeEvaluationError(f"{label} must be UTF-8 JSON") from error
    return _object(value, label)


def _parse_runtime_cases(
    value: object, corpus: EvaluationCorpus
) -> tuple[RuntimeCaseIdentity, ...]:
    documents = _array(value, "suite.runtime_cases", 1_000)
    if len(documents) != len(corpus.cases):
        raise RuntimeEvaluationError("suite.runtime_cases must match corpus")
    values: list[RuntimeCaseIdentity] = []
    for index, (case, raw) in enumerate(zip(corpus.cases, documents, strict=True)):
        item = _object(raw, f"suite.runtime_cases[{index}]")
        _keys(
            item,
            {
                "case_id",
                "ledger_revision",
                "index_fingerprint",
                "graph_fingerprint",
                "reason_plan_fingerprint",
                "reason_result_fingerprint",
            },
            f"suite.runtime_cases[{index}]",
        )
        if item["case_id"] != case.case_id:
            raise RuntimeEvaluationError("suite runtime cases are not in corpus order")
        values.append(
            RuntimeCaseIdentity(
                case_id=case.case_id,
                ledger_revision=_pattern(item["ledger_revision"], _DIGEST, "ledger_revision"),
                index_fingerprint=_pattern(item["index_fingerprint"], _DIGEST, "index_fingerprint"),
                graph_fingerprint=_pattern(item["graph_fingerprint"], _DIGEST, "graph_fingerprint"),
                reason_plan_fingerprint=_optional_digest(item["reason_plan_fingerprint"]),
                reason_result_fingerprint=_optional_digest(item["reason_result_fingerprint"]),
            )
        )
    return tuple(values)


def _freeze_commands(commands: Sequence[Sequence[str]]) -> tuple[tuple[str, ...], ...]:
    if isinstance(commands, (str, bytes)) or not commands or len(commands) > _MAX_COMMANDS:
        raise RuntimeEvaluationError("commands must contain 1 to 100 argv values")
    frozen: list[tuple[str, ...]] = []
    for command in commands:
        if isinstance(command, (str, bytes)) or not 1 <= len(command) <= 100:
            raise RuntimeEvaluationError("each command must contain 1 to 100 arguments")
        argv = tuple(command)
        if any(not isinstance(value, str) or not 1 <= len(value) <= 10_000 for value in argv):
            raise RuntimeEvaluationError("command arguments must contain 1 to 10000 characters")
        if any("\x00" in value or _contains_absolute_path(value) for value in argv):
            raise RuntimeEvaluationError(
                "command arguments must not contain NUL, absolute physical paths, "
                "or parent traversal"
            )
        frozen.append(argv)
    return tuple(frozen)


def _parse_commands(value: object, path: str) -> tuple[tuple[str, ...], ...]:
    return _freeze_commands(_array(value, path, _MAX_COMMANDS))


def _contains_absolute_path(argument: str) -> bool:
    candidate = (
        argument.split("=", 1)[1] if argument.startswith("--") and "=" in argument else argument
    )
    posix = PurePosixPath(candidate)
    windows = PureWindowsPath(candidate)
    return (
        posix.is_absolute() or windows.is_absolute() or ".." in posix.parts or ".." in windows.parts
    )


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


def _string_map(value: object, path: str) -> dict[str, str]:
    root = _object(value, path)
    if not root or len(root) > 100:
        raise RuntimeEvaluationError(f"{path} must contain 1 to 100 entries")
    result: dict[str, str] = {}
    for key, item in root.items():
        if not 1 <= len(key) <= 200:
            raise RuntimeEvaluationError(f"{path} has an invalid key")
        result[key] = _string(item, f"{path}.{key}", 200)
    if tuple(result) != tuple(sorted(result)):
        raise RuntimeEvaluationError(f"{path} keys must be sorted")
    return result


def _safe_file_name(value: object, path: str) -> str:
    name = _string(value, path, 200)
    if Path(name).name != name or name in {".", ".."} or not name.endswith(".json"):
        raise RuntimeEvaluationError(f"{path} must be one JSON file name")
    return name


def _optional_digest(value: object) -> str | None:
    return None if value is None else _pattern(value, _DIGEST, "optional digest")


def _optional_number(value: object, path: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeEvaluationError(f"{path} must be a number or null")
    return float(value)


def _object(value: object, path: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise RuntimeEvaluationError(f"{path} must be an object")
    return cast(dict[str, Any], value)


def _array(value: object, path: str, maximum: int) -> list[Any]:
    if not isinstance(value, list) or len(value) > maximum:
        raise RuntimeEvaluationError(f"{path} must be an array of at most {maximum} values")
    return cast(list[Any], value)


def _keys(value: Mapping[str, object], required: set[str], path: str) -> None:
    if set(value) != required:
        raise RuntimeEvaluationError(f"{path} fields differ from the closed contract")


def _pattern(value: object, pattern: re.Pattern[str], path: str) -> str:
    text = _string(value, path, 200)
    if pattern.fullmatch(text) is None:
        raise RuntimeEvaluationError(f"{path} has an invalid value")
    return text


def _string(value: object, path: str, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise RuntimeEvaluationError(f"{path} must contain 1 to {maximum} characters")
    return value
