import copy
import hashlib
import itertools
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import praxisledger.evaluation_runtime as runtime
from praxisledger.evaluation import (
    CaseResult,
    EvaluationCorpus,
    EvaluationRun,
    MeasuredCaseResult,
    canonical_json,
    fingerprint_document,
    load_evaluation_corpus,
)
from praxisledger.evaluation_adapters import (
    RuntimeEvaluationError,
    RuntimeEvaluationIOError,
    RuntimeEvaluationProfile,
    load_runtime_evaluation_profile,
    parse_runtime_evaluation_profile,
)
from praxisledger.evaluation_runtime import (
    EvaluationSuite,
    file_digest,
    load_evaluation_suite,
    parse_evaluation_suite,
    run_runtime_evaluation_suite,
)

REPO_ROOT = Path(__file__).parents[2]
CORPUS_PATH = REPO_ROOT / "fixtures/evaluation/corpus-v1.json"
PROFILE_PATH = REPO_ROOT / "config/evaluation/runtime-profile-v1.json"
SOURCE_REVISION = "0123456789abcdef0123456789abcdef01234567"
COMMANDS = (("uv", "run", "praxisledger", "evaluate", "run-suite"),)


def _clocks(_: str) -> Any:
    values = itertools.count(1_000_000_000, 2_000_000)
    return lambda: next(values)


@pytest.fixture(scope="module")
def runtime_bundle(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite]:
    corpus = load_evaluation_corpus(CORPUS_PATH)
    profile = load_runtime_evaluation_profile(PROFILE_PATH, corpus)
    physical = "sha256:" + hashlib.sha256(CORPUS_PATH.read_bytes()).hexdigest()
    root = tmp_path_factory.mktemp("runtime-suite")
    suite = run_runtime_evaluation_suite(
        corpus,
        profile,
        source_revision=SOURCE_REVISION,
        corpus_file_digest=physical,
        application_root=root / "applications",
        output_directory=root / "reports",
        commands=COMMANDS,
        clock_ns_factory=_clocks,
    )
    return corpus, profile, physical, root / "reports", suite


def _suite_document(path: Path) -> dict[str, Any]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _resign(document: dict[str, Any]) -> None:
    body = dict(document)
    body.pop("suite_fingerprint", None)
    document["suite_fingerprint"] = fingerprint_document(body)


def _rewrite_first_report(
    directory: Path,
    report_mutation: Any | None = None,
    receipt_mutation: Any | None = None,
) -> None:
    suite_path = directory / "suite.json"
    suite = _suite_document(suite_path)
    report_path = directory / "snapshot-exact.json"
    if report_mutation is not None:
        report = _suite_document(report_path)
        report_mutation(report)
        report_body = dict(report)
        report_body.pop("report_fingerprint", None)
        report["report_fingerprint"] = fingerprint_document(report_body)
        report_path.write_text(canonical_json(report) + "\n", encoding="utf-8")
        payload = report_path.read_bytes()
        suite["reports"][0]["file_digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()
        suite["reports"][0]["report_fingerprint"] = report["report_fingerprint"]
    if receipt_mutation is not None:
        receipt_mutation(suite["reports"][0])
    _resign(suite)
    suite_path.write_text(canonical_json(suite) + "\n", encoding="utf-8")


def test_suite_round_trip_authenticates_runtime_identity_and_deltas(
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, profile, physical, reports, generated = runtime_bundle
    loaded = load_evaluation_suite(
        reports / "suite.json",
        corpus,
        corpus_file_digest=physical,
        runtime_profile=profile,
    )
    assert loaded == generated
    assert [item.treatment for item in loaded.reports] == [
        "snapshot-exact",
        "fts5-only",
        "exact-fts5",
        "graph-expansion",
        "graph-temporal",
        "graph-temporal-contradiction",
        "rule-reasoning",
    ]
    assert loaded.reports[0].deltas == ()
    assert len(loaded.reports[1].deltas) == 13
    assert loaded.reports[1].metrics()["evidence_precision_at_k"] == 0.9375
    assert loaded.reports[-1].metrics()["brier_score"] is None
    assert loaded.reports[-1].metrics()["citation_integrity_rate"] == 1.0
    assert all(item.reason_plan_fingerprint is not None for item in loaded.runtime_cases)
    assert all(item.reason_result_fingerprint is not None for item in loaded.runtime_cases)
    assert not (reports.parent / "applications").exists()
    report_document = _suite_document(reports / "rule-reasoning.json")
    environment = report_document["provenance"]["environment"]
    assert environment["runtime_case.case_001.ledger_revision"].startswith("sha256:")
    assert environment["runtime_case.case_001.reason_plan_fingerprint"].startswith("sha256:")


def test_fixed_clock_suite_fingerprint_does_not_depend_on_physical_output_path(
    tmp_path: Path,
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, profile, physical, _, first = runtime_bundle
    second = run_runtime_evaluation_suite(
        corpus,
        profile,
        source_revision=SOURCE_REVISION,
        corpus_file_digest=physical,
        application_root=tmp_path / "different-applications",
        output_directory=tmp_path / "different-reports",
        commands=COMMANDS,
        clock_ns_factory=_clocks,
    )
    assert second.suite_fingerprint == first.suite_fingerprint
    assert second.to_json() == first.to_json()


def test_post_run_assessor_rejects_wrong_temporal_answer_and_irrelevant_citation(
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, _, _, _, _ = runtime_bundle
    case = corpus.cases[7]
    expected = case.expected_evidence_ids[0]
    irrelevant = "evt_temporal_current#obs_temporal_current"
    single_case_corpus = replace(corpus, cases=(case,))
    wrong = CaseResult(
        case_id=case.case_id,
        retrieved_evidence_ids=(expected, irrelevant),
        answer_status="answered",
        answer_text="The project status was Bootstrap on 2026-07-19.",
        abstention_reason=None,
        cited_evidence_ids=(irrelevant,),
        confidence=0.9,
    )
    wrong_run = EvaluationRun(
        adapter_name="fixture",
        adapter_version="fixture/v1",
        measured_results=(MeasuredCaseResult(result=wrong, latency_ms=1.0),),
    )
    wrong_assessment = runtime._assess_run(single_case_corpus, wrong_run)[0]
    assert wrong_assessment.claim is not None
    assert wrong_assessment.claim.supported is False
    assert wrong_assessment.temporal_correct is False

    correct = replace(
        wrong,
        answer_text=cast(str, case.expected_answer_text),
        cited_evidence_ids=(expected,),
    )
    correct_run = replace(
        wrong_run,
        measured_results=(MeasuredCaseResult(result=correct, latency_ms=1.0),),
    )
    correct_assessment = runtime._assess_run(single_case_corpus, correct_run)[0]
    assert correct_assessment.claim is not None
    assert correct_assessment.claim.supported is True
    assert correct_assessment.temporal_correct is True


def test_suite_detects_report_corruption_and_stale_bindings(
    tmp_path: Path,
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, profile, _physical, reports, _ = runtime_bundle
    copied = tmp_path / "corrupt"
    shutil.copytree(reports, copied)
    with (copied / "snapshot-exact.json").open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(RuntimeEvaluationError, match="bytes differ"):
        load_evaluation_suite(copied / "suite.json", corpus)

    with pytest.raises(RuntimeEvaluationError, match="physical corpus digest"):
        load_evaluation_suite(
            reports / "suite.json",
            corpus,
            corpus_file_digest="sha256:" + "f" * 64,
        )
    stale_profile = replace(profile, profile_id="stale-profile")
    with pytest.raises(RuntimeEvaluationError, match="runtime profile differs"):
        load_evaluation_suite(reports / "suite.json", corpus, runtime_profile=stale_profile)
    wrong_corpus = replace(corpus, corpus_id="stale-corpus")
    with pytest.raises(RuntimeEvaluationError, match="corpus identity"):
        load_evaluation_suite(reports / "suite.json", wrong_corpus)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update(source_revision="A" * 40), "source_revision"),
        (lambda value: value.update(suite_id="INVALID"), "suite_id"),
        (lambda value: value["runtime_profile"].update(id="INVALID"), "runtime_profile.id"),
        (lambda value: value["schema_versions"].update(extra="v1"), "schema_versions"),
        (lambda value: value["environment"].pop("sqlite"), "environment fields"),
        (lambda value: value["environment"].update(sqlite_schema="7"), "environment identity"),
        (lambda value: value["commands"][0].append("/tmp/physical"), "absolute physical paths"),
        (lambda value: value["reports"].reverse(), "treatment order"),
        (lambda value: value["runtime_cases"].reverse(), "corpus order"),
        (
            lambda value: value["reports"][1]["deltas_from_previous"].reverse(),
            "canonical metric order",
        ),
    ],
)
def test_suite_parser_rejects_closed_contract_tampering(
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
    mutation: Any,
    message: str,
) -> None:
    corpus, _, _, reports, _ = runtime_bundle
    document = copy.deepcopy(_suite_document(reports / "suite.json"))
    mutation(document)
    _resign(document)
    with pytest.raises(RuntimeEvaluationError, match=message):
        parse_evaluation_suite(document, corpus, reports)


def test_suite_fingerprint_and_report_provenance_are_independently_authenticated(
    tmp_path: Path,
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, _, _, reports, _ = runtime_bundle
    document = _suite_document(reports / "suite.json")
    document["suite_fingerprint"] = "sha256:" + "0" * 64
    with pytest.raises(RuntimeEvaluationError, match="suite fingerprint"):
        parse_evaluation_suite(document, corpus, reports)

    copied = tmp_path / "provenance"
    shutil.copytree(reports, copied)
    report_path = copied / "snapshot-exact.json"
    report = _suite_document(report_path)
    report["provenance"]["commands"] = [["changed"]]
    body = dict(report)
    body.pop("report_fingerprint")
    report["report_fingerprint"] = fingerprint_document(body)
    report_path.write_text(
        json.dumps(report, allow_nan=False, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    suite = _suite_document(copied / "suite.json")
    payload = report_path.read_bytes()
    suite["reports"][0]["file_digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()
    suite["reports"][0]["report_fingerprint"] = report["report_fingerprint"]
    _resign(suite)
    (copied / "suite.json").write_text(json.dumps(suite), encoding="utf-8")
    with pytest.raises(RuntimeEvaluationError, match="commands differ"):
        load_evaluation_suite(copied / "suite.json", corpus)


def test_runner_rejects_invalid_inputs_before_creating_state(
    tmp_path: Path,
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, profile, physical, _, _ = runtime_bundle

    def execute(
        *,
        source_revision: str = SOURCE_REVISION,
        corpus_file_digest: str = physical,
        application_root: Path = tmp_path / "apps",
        output_directory: Path = tmp_path / "reports",
        commands: tuple[tuple[str, ...], ...] = COMMANDS,
        runtime_profile: RuntimeEvaluationProfile = profile,
    ) -> EvaluationSuite:
        return run_runtime_evaluation_suite(
            corpus,
            runtime_profile,
            source_revision=source_revision,
            corpus_file_digest=corpus_file_digest,
            application_root=application_root,
            output_directory=output_directory,
            commands=commands,
        )

    with pytest.raises(RuntimeEvaluationError, match="source_revision"):
        execute(source_revision="bad")
    with pytest.raises(RuntimeEvaluationError, match="corpus_file_digest"):
        execute(corpus_file_digest="bad")

    foreign_corpus = replace(
        corpus,
        corpus_id="praxisledger-foreign-v1",
        digest="sha256:" + "f" * 64,
    )
    profile_document = cast(dict[str, Any], json.loads(PROFILE_PATH.read_text(encoding="utf-8")))
    profile_document["corpus_id"] = foreign_corpus.corpus_id
    profile_document["corpus_digest"] = foreign_corpus.digest
    profile_body = dict(profile_document)
    profile_body.pop("profile_fingerprint")
    profile_document["profile_fingerprint"] = fingerprint_document(profile_body)
    foreign_profile = parse_runtime_evaluation_profile(profile_document, foreign_corpus)
    with pytest.raises(RuntimeEvaluationError, match="profile corpus identity differs"):
        execute(runtime_profile=foreign_profile)
    with pytest.raises(RuntimeEvaluationError, match="absolute physical paths"):
        execute(commands=(("praxisledger", "/tmp/corpus.json"),))

    existing_application = tmp_path / "existing-app"
    existing_application.mkdir()
    with pytest.raises(RuntimeEvaluationIOError, match="application root already exists"):
        execute(application_root=existing_application)
    existing_output = tmp_path / "existing-output"
    existing_output.mkdir()
    with pytest.raises(RuntimeEvaluationIOError, match="output directory already exists"):
        execute(output_directory=existing_output)


def test_suite_loader_rejects_profile_bound_to_a_different_corpus(
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, _, physical, reports, _ = runtime_bundle
    foreign_corpus = replace(
        corpus,
        corpus_id="praxisledger-foreign-v1",
        digest="sha256:" + "f" * 64,
    )
    document = cast(dict[str, Any], json.loads(PROFILE_PATH.read_text(encoding="utf-8")))
    document["corpus_id"] = foreign_corpus.corpus_id
    document["corpus_digest"] = foreign_corpus.digest
    body = dict(document)
    body.pop("profile_fingerprint")
    document["profile_fingerprint"] = fingerprint_document(body)
    foreign_profile = parse_runtime_evaluation_profile(document, foreign_corpus)
    with pytest.raises(RuntimeEvaluationError, match="profile corpus identity differs"):
        load_evaluation_suite(
            reports / "suite.json",
            corpus,
            corpus_file_digest=physical,
            runtime_profile=foreign_profile,
        )


def test_bounded_file_digest_rejects_missing_fifo_and_oversized_files(tmp_path: Path) -> None:
    regular = tmp_path / "regular.bin"
    regular.write_bytes(b"abc")
    assert file_digest(regular, maximum=3) == (
        "sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    with pytest.raises(RuntimeEvaluationError, match="exceeds"):
        file_digest(regular, maximum=2)
    with pytest.raises(RuntimeEvaluationIOError, match="cannot read"):
        file_digest(tmp_path / "missing", maximum=10)
    fifo = tmp_path / "input.fifo"
    os.mkfifo(fifo)
    with pytest.raises(RuntimeEvaluationIOError, match="not a regular file"):
        file_digest(fifo, maximum=10)


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("adapter_name", "adapter name differs"),
        ("receipt_adapter_version", "adapter version differs"),
        ("source_revision", "source revision"),
        ("profile_adapter_version", "runtime profile"),
        ("schema_versions", "schema versions differ"),
        ("policy_version", "policy version differs"),
        ("adapter_provenance", "adapter provenance differs"),
        ("environment", "runtime identities differ"),
        ("seed", "must not declare a seed"),
        ("report_fingerprint", "report fingerprint differs"),
        ("metrics", "metrics differ"),
        ("deltas", "deltas do not match"),
    ],
)
def test_suite_cross_authenticates_each_report_and_receipt_field(
    tmp_path: Path,
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
    case: str,
    message: str,
) -> None:
    corpus, _, _, reports, _ = runtime_bundle
    copied = tmp_path / case
    shutil.copytree(reports, copied)

    if case == "adapter_name":
        _rewrite_first_report(
            copied,
            lambda report: (
                report["adapter"].update(name="changed"),
                report["provenance"].update(
                    adapter_versions={"changed": report["adapter"]["version"]}
                ),
            ),
        )
    elif case == "receipt_adapter_version":
        _rewrite_first_report(
            copied, receipt_mutation=lambda receipt: receipt.update(adapter_version="changed")
        )
    elif case == "source_revision":
        _rewrite_first_report(
            copied,
            lambda report: report["provenance"].update(source_revision="f" * 40),
        )
    elif case == "profile_adapter_version":
        _rewrite_first_report(
            copied,
            lambda report: (
                report["adapter"].update(version="changed"),
                report["provenance"].update(adapter_versions={"snapshot-exact": "changed"}),
            ),
            lambda receipt: receipt.update(adapter_version="changed"),
        )
    elif case == "schema_versions":
        _rewrite_first_report(
            copied,
            lambda report: report["provenance"]["schema_versions"].update(extra="v1"),
        )
    elif case == "policy_version":
        _rewrite_first_report(
            copied,
            lambda report: report["provenance"].update(policy_version="sha256:" + "f" * 64),
        )
    elif case == "adapter_provenance":
        _rewrite_first_report(
            copied,
            lambda report: report["provenance"]["adapter_versions"].update(extra="v1"),
        )
    elif case == "environment":
        _rewrite_first_report(
            copied,
            lambda report: report["provenance"]["environment"].update(extra="v1"),
        )
    elif case == "seed":
        _rewrite_first_report(copied, lambda report: report["provenance"].update(seed=1))
    elif case == "report_fingerprint":
        _rewrite_first_report(
            copied,
            receipt_mutation=lambda receipt: receipt.update(
                report_fingerprint="sha256:" + "f" * 64
            ),
        )
    elif case == "metrics":
        _rewrite_first_report(
            copied,
            receipt_mutation=lambda receipt: receipt["metrics"].update(
                evidence_precision_at_k=0.123
            ),
        )
    else:
        _rewrite_first_report(
            copied,
            receipt_mutation=lambda receipt: receipt["deltas_from_previous"].append(
                {
                    "metric": "abstention_correctness_rate",
                    "direction": "higher",
                    "previous": 0.0,
                    "current": 0.0,
                    "delta": 0.0,
                    "disposition": "unchanged",
                }
            ),
        )

    with pytest.raises(RuntimeEvaluationError, match=message):
        load_evaluation_suite(copied / "suite.json", corpus)


def test_suite_rejects_structural_collection_and_file_name_boundaries(
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, _, _, reports, _ = runtime_bundle
    mutations = [
        (lambda value: value.update(schema_version="v2"), "schema_version"),
        (lambda value: value["reports"].pop(), "every treatment"),
        (lambda value: value["runtime_cases"].pop(), "must match corpus"),
        (
            lambda value: value["reports"][0].update(file_name="changed.json"),
            "file name does not match",
        ),
        (
            lambda value: value["reports"][0].update(file_name="../escape.json"),
            "one JSON file name",
        ),
        (lambda value: value.update(commands=[]), "commands must contain"),
        (lambda value: value.update(schema_versions={}), "1 to 100 entries"),
    ]
    for mutation, message in mutations:
        document = copy.deepcopy(_suite_document(reports / "suite.json"))
        mutation(document)
        _resign(document)
        with pytest.raises(RuntimeEvaluationError, match=message):
            parse_evaluation_suite(document, corpus, reports)


def test_runtime_helpers_fail_closed_on_output_and_command_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(RuntimeEvaluationError, match="1 to 100 argv"):
        runtime._freeze_commands([])
    with pytest.raises(RuntimeEvaluationError, match="1 to 100 argv"):
        runtime._freeze_commands("command")
    with pytest.raises(RuntimeEvaluationError, match="each command"):
        runtime._freeze_commands(((),))
    with pytest.raises(RuntimeEvaluationError, match="arguments must contain"):
        runtime._freeze_commands((("",),))
    with pytest.raises(RuntimeEvaluationError, match="NUL"):
        runtime._freeze_commands((("bad\x00value",),))
    with pytest.raises(RuntimeEvaluationError, match="absolute physical"):
        runtime._freeze_commands((("--corpus=/tmp/corpus.json",),))
    with pytest.raises(RuntimeEvaluationError, match="parent traversal"):
        runtime._freeze_commands((("--corpus=../private/corpus.json",),))

    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(RuntimeEvaluationIOError, match="already exists"):
        runtime._publish_directory(existing, {"suite.json": b"{}\n"})

    monkeypatch.setattr(runtime, "_MAX_OUTPUT_BYTES", 1)
    with pytest.raises(RuntimeEvaluationError, match="bundle exceeds"):
        runtime._publish_directory(tmp_path / "bundle-large", {"suite.json": b"{}"})
    monkeypatch.setattr(runtime, "_MAX_OUTPUT_BYTES", 1_000)
    monkeypatch.setattr(runtime, "_MAX_REPORT_BYTES", 1)
    with pytest.raises(RuntimeEvaluationError, match="too large"):
        runtime._publish_directory(tmp_path / "file-large", {"suite.json": b"{}"})
    monkeypatch.setattr(runtime, "_MAX_REPORT_BYTES", 1_000)
    with pytest.raises(RuntimeEvaluationError, match="one JSON file name"):
        runtime._publish_directory(tmp_path / "bad-name", {"../escape.json": b"{}"})

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(RuntimeEvaluationIOError, match="ancestor must not be a symlink"):
        runtime._publish_directory(linked_parent / "reports", {"suite.json": b"{}"})

    parent_file = tmp_path / "parent-file"
    parent_file.write_text("not a directory", encoding="utf-8")
    with pytest.raises(RuntimeEvaluationIOError, match="cannot create evaluation output parent"):
        runtime._publish_directory(parent_file / "reports", {"suite.json": b"{}"})

    race_target = tmp_path / "race-target"
    rename_noreplace = runtime._rename_directory_noreplace

    def create_destination_before_publish(source: Path, target: Path) -> None:
        target.mkdir()
        (target / "owner.txt").write_text("concurrent owner", encoding="utf-8")
        rename_noreplace(source, target)

    monkeypatch.setattr(
        runtime,
        "_rename_directory_noreplace",
        create_destination_before_publish,
    )
    with pytest.raises(RuntimeEvaluationIOError, match="already exists"):
        runtime._publish_directory(race_target, {"suite.json": b"{}\n"})
    assert (race_target / "owner.txt").read_text(encoding="utf-8") == "concurrent owner"
    assert not tuple(tmp_path.glob(".race-target.*.tmp"))
    monkeypatch.setattr(runtime, "_rename_directory_noreplace", rename_noreplace)

    atomic = tmp_path / "atomic"
    monkeypatch.setattr(
        runtime.os,
        "fsync",
        lambda _: (_ for _ in ()).throw(OSError("simulated write failure")),
    )
    with pytest.raises(RuntimeEvaluationIOError, match="cannot publish"):
        runtime._publish_directory(
            atomic,
            {"first.json": b"{}\n", "second.json": b"{}\n"},
        )
    assert not atomic.exists()
    assert not tuple(tmp_path.glob(".atomic.*.tmp"))


def test_suite_file_and_delta_scalar_boundaries(
    tmp_path: Path,
    runtime_bundle: tuple[EvaluationCorpus, RuntimeEvaluationProfile, str, Path, EvaluationSuite],
) -> None:
    corpus, _, _, reports, _ = runtime_bundle
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{", encoding="utf-8")
    with pytest.raises(RuntimeEvaluationError, match="UTF-8 JSON"):
        load_evaluation_suite(malformed, corpus)
    fifo = tmp_path / "suite.fifo"
    os.mkfifo(fifo)
    with pytest.raises(RuntimeEvaluationIOError, match="not a regular file"):
        load_evaluation_suite(fifo, corpus)

    document = copy.deepcopy(_suite_document(reports / "suite.json"))
    document["reports"][1]["deltas_from_previous"][0]["direction"] = "lower"
    _resign(document)
    with pytest.raises(RuntimeEvaluationError, match="metric direction"):
        parse_evaluation_suite(document, corpus, reports)

    document = copy.deepcopy(_suite_document(reports / "suite.json"))
    document["reports"][1]["deltas_from_previous"][0]["disposition"] = "invented"
    _resign(document)
    with pytest.raises(RuntimeEvaluationError, match="disposition"):
        parse_evaluation_suite(document, corpus, reports)

    document = copy.deepcopy(_suite_document(reports / "suite.json"))
    document["reports"][1]["deltas_from_previous"][0]["delta"] = True
    _resign(document)
    with pytest.raises(RuntimeEvaluationError, match="number or null"):
        parse_evaluation_suite(document, corpus, reports)
