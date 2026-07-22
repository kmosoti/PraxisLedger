import hashlib
import json
import os
import runpy
import sys
from pathlib import Path

import pytest

from praxisledger.cli import main
from praxisledger.contracts import SCHEMA_NAMES
from praxisledger.evaluation import fingerprint_document
from praxisledger.evaluation_adapters import TREATMENTS
from praxisledger.ledger import Ledger

REPO_ROOT = Path(__file__).parents[2]
INGESTION_FIXTURES = REPO_ROOT / "fixtures/ingestion"
RETRIEVAL_FIXTURES = REPO_ROOT / "fixtures/retrieval"
REASON_FIXTURES = REPO_ROOT / "fixtures/reasoning"
EVALUATION_CORPUS = REPO_ROOT / "fixtures/evaluation/corpus-v1.json"
EVALUATION_PROFILE = REPO_ROOT / "config/evaluation/runtime-profile-v1.json"
SOURCE_REVISION = "0123456789abcdef0123456789abcdef01234567"


def test_status_defaults_to_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "praxisledger.project-status/v1"
    assert payload["milestone"] == "alpha"
    assert "sqlite-ledger" in payload["implemented"]
    assert "temporal-graph" in payload["implemented"]
    assert "temporal-graph" not in payload["planned"]


def test_status_supports_explicit_text(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status", "--format", "text"]) == 0

    output = capsys.readouterr().out
    assert "PraxisLedger 0.1.0.dev0 (alpha)" in output
    assert "implemented: contract-inspection, versioned-contracts, sqlite-ledger" in output
    assert "markdown-projection, temporal-graph, evidence-bound-reasoning" in output
    assert "okf-compatible-projection, alpha-evaluation-gate" in output
    assert "planned: vector-fallback" in output


def test_schema_list_defaults_to_versioned_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["schemas", "list"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "praxisledger.schema-catalog/v1"
    assert [item["name"] for item in payload["schemas"]] == list(SCHEMA_NAMES)


def test_schema_list_supports_text(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["schemas", "list", "--format", "text"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(SCHEMA_NAMES)
    assert lines[0].startswith("answer: https://schemas.praxisledger.dev/v1/")


def test_schema_show_emits_canonical_document(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["schemas", "show", "evidence_event"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["$id"].endswith("/evidence_event.schema.json")
    assert payload["properties"]["observations"]["minItems"] == 1


def test_version_flag_exits_successfully(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        main(["--version"])

    assert raised.value.code == 0
    assert capsys.readouterr().out == "praxisledger 0.1.0.dev0\n"


def test_command_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        main([])

    assert raised.value.code == 2
    assert "the following arguments are required: command" in capsys.readouterr().err


def test_python_module_entrypoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["praxisledger", "status"])

    with pytest.raises(SystemExit) as raised:
        runpy.run_module("praxisledger", run_name="__main__")

    assert raised.value.code == 0


def test_artifact_and_event_ingest_default_to_versioned_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    application = tmp_path / "ledger"
    artifact_arguments = [
        "ingest",
        "artifact",
        "--application-directory",
        str(application),
        "--document",
        str(INGESTION_FIXTURES / "artifact-v1.json"),
        "--content",
        str(INGESTION_FIXTURES / "artifact-v1.txt"),
    ]
    assert main(artifact_arguments) == 0
    artifact_created = json.loads(capsys.readouterr().out)
    assert artifact_created["schema_version"] == "praxisledger.ingest_result/v1"
    assert artifact_created["operation"] == "artifact"
    assert artifact_created["disposition"] == "created"
    assert artifact_created["record"]["digest"] == artifact_created["record_id"]

    assert main(artifact_arguments) == 0
    artifact_existing = json.loads(capsys.readouterr().out)
    assert artifact_existing["disposition"] == "existing"
    assert artifact_existing["record"] == artifact_created["record"]
    assert artifact_existing["record_fingerprint"] == artifact_created["record_fingerprint"]

    event_arguments = [
        "ingest",
        "event",
        "--application-directory",
        str(application),
        "--document",
        str(INGESTION_FIXTURES / "evidence-event-v1.json"),
    ]
    assert main(event_arguments) == 0
    event_created = json.loads(capsys.readouterr().out)
    assert event_created["operation"] == "evidence_event"
    assert event_created["disposition"] == "created"
    assert event_created["record_id"] == "evt_ingestion_fixture"
    assert [item["observation_id"] for item in event_created["record"]["observations"]] == [
        "obs_second_lexically",
        "obs_first_lexically",
    ]

    with Ledger.open(application) as ledger:
        stored_artifact = ledger.repository.read_artifact(artifact_created["record_id"])
        stored_event = ledger.repository.read_event(event_created["record_id"])
        assert stored_artifact is not None
        assert stored_event is not None
        assert stored_artifact.as_dict() == artifact_created["record"]
        assert stored_event.as_dict() == event_created["record"]


def test_ingest_supports_explicit_text_without_changing_behavior(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    application = tmp_path / "ledger"
    assert (
        main(
            [
                "ingest",
                "artifact",
                "--application-directory",
                str(application),
                "--document",
                str(INGESTION_FIXTURES / "artifact-v1.json"),
                "--content",
                str(INGESTION_FIXTURES / "artifact-v1.txt"),
                "--format",
                "text",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out.strip().split()
    assert output[:2] == ["artifact", "created"]
    assert output[2].startswith("sha256:")
    assert output[3].startswith("sha256:")


def test_invalid_input_is_json_exit_three_and_does_not_create_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    invalid_document = tmp_path / "invalid.json"
    invalid_document.write_text('{"schema_version":"praxisledger.artifact/v2"}', encoding="utf-8")
    application = tmp_path / "must-not-exist"

    exit_code = main(
        [
            "ingest",
            "artifact",
            "--application-directory",
            str(application),
            "--document",
            str(invalid_document),
            "--content",
            str(INGESTION_FIXTURES / "artifact-v1.txt"),
        ]
    )
    captured = capsys.readouterr()
    failure = json.loads(captured.err)

    assert exit_code == 3
    assert captured.out == ""
    assert failure["schema_version"] == "praxisledger.ingest_result/v1"
    assert failure["ok"] is False
    assert failure["operation"] == "artifact"
    assert failure["error"]["code"] == "invalid_document"
    assert not application.exists()


def test_missing_input_file_and_reference_have_distinct_stable_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    application = tmp_path / "ledger"
    missing_file_exit = main(
        [
            "ingest",
            "event",
            "--application-directory",
            str(application),
            "--document",
            str(tmp_path / "missing.json"),
        ]
    )
    missing_file = json.loads(capsys.readouterr().err)
    assert missing_file_exit == 3
    assert missing_file["error"]["code"] == "input_io"
    assert not application.exists()

    missing_reference_exit = main(
        [
            "ingest",
            "event",
            "--application-directory",
            str(application),
            "--document",
            str(INGESTION_FIXTURES / "evidence-event-v1.json"),
        ]
    )
    missing_reference = json.loads(capsys.readouterr().err)
    assert missing_reference_exit == 4
    assert missing_reference["error"]["code"] == "missing_reference"


def test_non_regular_input_is_rejected_without_blocking_or_creating_a_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fifo = tmp_path / "event.fifo"
    os.mkfifo(fifo)
    application = tmp_path / "ledger"

    exit_code = main(
        [
            "ingest",
            "event",
            "--application-directory",
            str(application),
            "--document",
            str(fifo),
        ]
    )
    failure = json.loads(capsys.readouterr().err)
    assert exit_code == 3
    assert failure["error"]["code"] == "input_io"
    assert "not a regular file" in failure["error"]["message"]
    assert not application.exists()

    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b" " * (1024 * 1024 + 1))
    oversized_exit = main(
        [
            "ingest",
            "event",
            "--application-directory",
            str(application),
            "--document",
            str(oversized),
        ]
    )
    oversized_failure = json.loads(capsys.readouterr().err)
    assert oversized_exit == 3
    assert oversized_failure["error"]["code"] == "unsafe_payload_size"
    assert not application.exists()


def test_conflict_is_exit_four_and_storage_failure_is_exit_five(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    application = tmp_path / "ledger"
    artifact_arguments = [
        "ingest",
        "artifact",
        "--application-directory",
        str(application),
        "--document",
        str(INGESTION_FIXTURES / "artifact-v1.json"),
        "--content",
        str(INGESTION_FIXTURES / "artifact-v1.txt"),
    ]
    assert main(artifact_arguments) == 0
    capsys.readouterr()

    conflicting = json.loads((INGESTION_FIXTURES / "artifact-v1.json").read_text())
    conflicting["metadata"]["purpose"] = "conflict"
    conflict_path = tmp_path / "conflict.json"
    conflict_path.write_text(json.dumps(conflicting), encoding="utf-8")
    artifact_arguments[artifact_arguments.index(str(INGESTION_FIXTURES / "artifact-v1.json"))] = (
        str(conflict_path)
    )
    assert main(artifact_arguments) == 4
    conflict = json.loads(capsys.readouterr().err)
    assert conflict["error"]["code"] == "conflict"

    not_a_directory = tmp_path / "not-a-directory"
    not_a_directory.write_text("file", encoding="utf-8")
    storage_exit = main(
        [
            "ingest",
            "artifact",
            "--application-directory",
            str(not_a_directory),
            "--document",
            str(INGESTION_FIXTURES / "artifact-v1.json"),
            "--content",
            str(INGESTION_FIXTURES / "artifact-v1.txt"),
        ]
    )
    storage = json.loads(capsys.readouterr().err)
    assert storage_exit == 5
    assert storage["error"]["code"] == "storage_failure"

    event_storage_exit = main(
        [
            "ingest",
            "event",
            "--application-directory",
            str(not_a_directory),
            "--document",
            str(INGESTION_FIXTURES / "evidence-event-v1.json"),
        ]
    )
    event_storage = json.loads(capsys.readouterr().err)
    assert event_storage_exit == 5
    assert event_storage["error"]["code"] == "storage_failure"


def test_ingest_text_errors_are_explicit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(
        [
            "ingest",
            "event",
            "--application-directory",
            str(tmp_path / "ledger"),
            "--document",
            str(tmp_path / "missing.json"),
            "--format",
            "text",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 3
    assert captured.out == ""
    assert captured.err.startswith("input_io: cannot read event document file")


def test_index_retrieve_and_project_are_json_first_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    application = tmp_path / "ledger"
    assert (
        main(
            [
                "ingest",
                "artifact",
                "--application-directory",
                str(application),
                "--document",
                str(INGESTION_FIXTURES / "artifact-v1.json"),
                "--content",
                str(INGESTION_FIXTURES / "artifact-v1.txt"),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                "ingest",
                "event",
                "--application-directory",
                str(application),
                "--document",
                str(INGESTION_FIXTURES / "evidence-event-v1.json"),
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert main(["index", "rebuild", "--application-directory", str(application)]) == 0
    index_result = json.loads(capsys.readouterr().out)
    assert index_result["schema_version"] == "praxisledger.index_result/v1"
    assert index_result["entry_count"] == 3

    assert (
        main(
            [
                "retrieve",
                "--application-directory",
                str(application),
                "--request",
                str(RETRIEVAL_FIXTURES / "lexical-request-v1.json"),
            ]
        )
        == 0
    )
    retrieval_result = json.loads(capsys.readouterr().out)
    assert retrieval_result["schema_version"] == "praxisledger.retrieval_result/v1"
    assert retrieval_result["ledger_revision"] == index_result["ledger_revision"]
    assert retrieval_result["hits"][0]["source"]["kind"] == "observation"

    assert (
        main(
            [
                "retrieve",
                "--application-directory",
                str(application),
                "--request",
                str(RETRIEVAL_FIXTURES / "exact-request-v1.json"),
                "--format",
                "text",
            ]
        )
        == 0
    )
    retrieval_text = capsys.readouterr().out
    assert "ret_ingestion_event" in retrieval_text
    assert "event:evt_ingestion_fixture\texact" in retrieval_text

    assert (
        main(
            [
                "index",
                "rebuild",
                "--application-directory",
                str(application),
                "--format",
                "text",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.startswith("rebuild sha256:")

    output = tmp_path / "evidence.md"
    assert (
        main(
            [
                "project",
                "markdown",
                "--application-directory",
                str(application),
                "--ledger-revision",
                index_result["ledger_revision"],
                "--output",
                str(output),
            ]
        )
        == 0
    )
    projection_result = json.loads(capsys.readouterr().out)
    assert projection_result["schema_version"] == "praxisledger.projection_result/v1"
    assert projection_result["byte_size"] == len(output.read_bytes())
    assert projection_result["content_digest"].startswith("sha256:")

    text_output = tmp_path / "evidence-text.md"
    assert (
        main(
            [
                "project",
                "markdown",
                "--application-directory",
                str(application),
                "--ledger-revision",
                index_result["ledger_revision"],
                "--output",
                str(text_output),
                "--format",
                "text",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.startswith("markdown sha256:")


def test_retrieval_cli_has_stable_invalid_stale_and_output_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    invalid_request = tmp_path / "invalid-retrieval.json"
    invalid_request.write_text(
        json.dumps(
            {
                "schema_version": "praxisledger.retrieval_request/v1",
                "request_id": "ret_raw_fts",
                "fts": "* OR lexical_fts:everything",
                "limit": 100,
            }
        ),
        encoding="utf-8",
    )
    application = tmp_path / "invalid-must-not-exist"
    assert (
        main(
            [
                "retrieve",
                "--application-directory",
                str(application),
                "--request",
                str(invalid_request),
            ]
        )
        == 3
    )
    invalid = json.loads(capsys.readouterr().err)
    assert invalid["error"]["code"] == "invalid_request"
    assert not application.exists()

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{", encoding="utf-8")
    assert (
        main(
            [
                "retrieve",
                "--application-directory",
                str(application),
                "--request",
                str(malformed),
            ]
        )
        == 3
    )
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "invalid_request"

    empty_application = tmp_path / "empty"
    assert (
        main(
            [
                "retrieve",
                "--application-directory",
                str(empty_application),
                "--request",
                str(RETRIEVAL_FIXTURES / "lexical-request-v1.json"),
            ]
        )
        == 4
    )
    stale = json.loads(capsys.readouterr().err)
    assert stale["error"]["code"] == "stale_index"

    assert (
        main(
            [
                "retrieve",
                "--application-directory",
                str(empty_application),
                "--request",
                str(RETRIEVAL_FIXTURES / "lexical-request-v1.json"),
                "--format",
                "text",
            ]
        )
        == 4
    )
    assert capsys.readouterr().err.startswith("stale_index:")

    with Ledger.open(empty_application) as ledger:
        revision = ledger.ledger_revision()
    existing = tmp_path / "existing.md"
    existing.write_text("owned", encoding="utf-8")
    assert (
        main(
            [
                "project",
                "markdown",
                "--application-directory",
                str(empty_application),
                "--ledger-revision",
                revision,
                "--output",
                str(existing),
            ]
        )
        == 4
    )
    projection_error = json.loads(capsys.readouterr().err)
    assert projection_error["error"]["code"] == "output_exists"
    assert existing.read_text(encoding="utf-8") == "owned"

    invalid_revision_output = tmp_path / "invalid-revision.md"
    assert (
        main(
            [
                "project",
                "markdown",
                "--application-directory",
                str(empty_application),
                "--ledger-revision",
                "latest",
                "--output",
                str(invalid_revision_output),
                "--format",
                "text",
            ]
        )
        == 3
    )
    assert capsys.readouterr().err.startswith("invalid_request:")


def test_new_commands_map_open_failures_and_index_content_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    not_a_directory = tmp_path / "not-a-directory"
    not_a_directory.write_text("file", encoding="utf-8")

    for arguments in (
        [
            "retrieve",
            "--application-directory",
            str(not_a_directory),
            "--request",
            str(RETRIEVAL_FIXTURES / "exact-request-v1.json"),
        ],
        ["index", "rebuild", "--application-directory", str(not_a_directory)],
        [
            "project",
            "markdown",
            "--application-directory",
            str(not_a_directory),
            "--ledger-revision",
            "sha256:" + "1" * 64,
            "--output",
            str(tmp_path / "unused.md"),
        ],
        [
            "reason",
            "--application-directory",
            str(not_a_directory),
            "--request",
            str(REASON_FIXTURES / "fact-request-v1.json"),
        ],
        [
            "project",
            "reasoning",
            "--application-directory",
            str(not_a_directory),
            "--execution-id",
            "exec_" + "1" * 32,
            "--ledger-revision",
            "sha256:" + "1" * 64,
            "--kind",
            "markdown",
            "--output",
            str(tmp_path / "unused-reason.md"),
        ],
    ):
        assert main(arguments) == 5
        assert json.loads(capsys.readouterr().err)["error"]["code"] == "storage_failure"

    application = tmp_path / "invalid-text-ledger"
    invalid_bytes = b"\xff"
    invalid_artifact = json.loads((INGESTION_FIXTURES / "artifact-v1.json").read_text())
    invalid_artifact["digest"] = f"sha256:{hashlib.sha256(invalid_bytes).hexdigest()}"
    invalid_artifact["original_byte_size"] = 1
    invalid_artifact["stored_byte_size"] = 1
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(invalid_artifact, invalid_bytes)

    assert main(["index", "rebuild", "--application-directory", str(application)]) == 5
    failure = json.loads(capsys.readouterr().err)
    assert failure["schema_version"] == "praxisledger.index_result/v1"
    assert failure["error"]["code"] == "storage_failure"

    assert (
        main(
            [
                "index",
                "rebuild",
                "--application-directory",
                str(application),
                "--format",
                "text",
            ]
        )
        == 5
    )
    assert capsys.readouterr().err.startswith("storage_failure:")


def test_evaluate_cli_runs_verifies_and_gates_one_authenticated_suite(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("corpus.json").write_bytes(EVALUATION_CORPUS.read_bytes())
    Path("profile.json").write_bytes(EVALUATION_PROFILE.read_bytes())
    run_arguments = [
        "evaluate",
        "run-suite",
        "--corpus",
        "corpus.json",
        "--profile",
        "profile.json",
        "--source-revision",
        SOURCE_REVISION,
        "--output-directory",
        "reports",
    ]
    assert main(run_arguments) == 0
    suite = json.loads(capsys.readouterr().out)
    assert suite["schema_version"] == "praxisledger.evaluation_suite/v1"
    assert suite["source_revision"] == SOURCE_REVISION
    assert len(suite["reports"]) == 7
    assert suite["commands"] == [["praxisledger", *run_arguments]]
    assert str(tmp_path) not in json.dumps(suite)

    verify_arguments = [
        "evaluate",
        "verify-suite",
        "--corpus",
        "corpus.json",
        "--profile",
        "profile.json",
        "--suite",
        "reports/suite.json",
    ]
    assert main(verify_arguments) == 0
    verification = json.loads(capsys.readouterr().out)
    assert verification == {
        "corpus_digest": suite["corpus_digest"],
        "ok": True,
        "report_count": 7,
        "schema_version": "praxisledger.evaluation_suite_verification/v1",
        "source_revision": SOURCE_REVISION,
        "suite_fingerprint": suite["suite_fingerprint"],
        "suite_id": "alpha-runtime-v2",
    }

    policy = {
        "schema_version": "praxisledger.evaluation_gate_policy/v2",
        "policy_id": "cli-test-policy-v2",
        "corpus_id": suite["corpus_id"],
        "corpus_digest": suite["corpus_digest"],
        "suite_id": suite["suite_id"],
        "required_schema_versions": suite["schema_versions"],
        "required_treatments": list(TREATMENTS),
        "latency_mode": "advisory",
        "rules": [
            {
                "treatment": "rule-reasoning",
                "metric": "citation_integrity_rate",
                "comparator": "minimum",
                "threshold": 1.0,
                "enforcement": "required",
            }
        ],
        "regressions": [],
    }
    policy["policy_fingerprint"] = fingerprint_document(policy)
    Path("policy.json").write_text(json.dumps(policy), encoding="utf-8")
    gate_arguments = [
        "evaluate",
        "gate",
        "--corpus",
        "corpus.json",
        "--profile",
        "profile.json",
        "--suite",
        "reports/suite.json",
        "--policy",
        "policy.json",
        "--output",
        "gate-result.json",
    ]
    assert main(gate_arguments) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "passed"
    assert result["checks"][0]["actual"] == 1.0
    assert json.loads(Path("gate-result.json").read_text()) == result

    assert main([*verify_arguments, "--format", "text"]) == 0
    assert capsys.readouterr().out.startswith("verified alpha-runtime-v2 7 reports sha256:")


def test_evaluate_cli_returns_exit_six_for_failed_required_gate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("corpus.json").write_bytes(EVALUATION_CORPUS.read_bytes())
    Path("profile.json").write_bytes(EVALUATION_PROFILE.read_bytes())
    assert (
        main(
            [
                "evaluate",
                "run-suite",
                "--corpus",
                "corpus.json",
                "--profile",
                "profile.json",
                "--source-revision",
                SOURCE_REVISION,
                "--output-directory",
                "reports",
            ]
        )
        == 0
    )
    suite = json.loads(capsys.readouterr().out)
    policy = {
        "schema_version": "praxisledger.evaluation_gate_policy/v2",
        "policy_id": "cli-failing-policy-v2",
        "corpus_id": suite["corpus_id"],
        "corpus_digest": suite["corpus_digest"],
        "suite_id": suite["suite_id"],
        "required_schema_versions": suite["schema_versions"],
        "required_treatments": list(TREATMENTS),
        "latency_mode": "advisory",
        "rules": [
            {
                "treatment": "rule-reasoning",
                "metric": "exact_match_rate",
                "comparator": "minimum",
                "threshold": 1.0,
                "enforcement": "required",
            }
        ],
        "regressions": [],
    }
    policy["policy_fingerprint"] = fingerprint_document(policy)
    Path("policy.json").write_text(json.dumps(policy), encoding="utf-8")
    exit_code = main(
        [
            "evaluate",
            "gate",
            "--corpus",
            "corpus.json",
            "--profile",
            "profile.json",
            "--suite",
            "reports/suite.json",
            "--policy",
            "policy.json",
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert exit_code == 6
    assert result["status"] == "failed"
    assert result["checks"][0]["passed"] is False


def test_evaluate_cli_rejects_physical_provenance_paths_and_invalid_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main(
        [
            "evaluate",
            "run-suite",
            "--corpus",
            str(EVALUATION_CORPUS),
            "--profile",
            str(EVALUATION_PROFILE),
            "--source-revision",
            SOURCE_REVISION,
            "--output-directory",
            "reports",
        ]
    )
    failure = json.loads(capsys.readouterr().err)
    assert exit_code == 3
    assert failure["error"]["code"] == "invalid_evaluation"
    assert "relative path" in failure["error"]["message"]
    assert not (Path.cwd() / "reports").exists()

    invalid = tmp_path / "invalid-profile.json"
    invalid.write_text("{}", encoding="utf-8")
    exit_code = main(
        [
            "evaluate",
            "verify-suite",
            "--corpus",
            str(EVALUATION_CORPUS),
            "--profile",
            str(invalid),
            "--suite",
            str(tmp_path / "missing-suite.json"),
            "--format",
            "text",
        ]
    )
    assert exit_code == 3
    assert capsys.readouterr().err.startswith("invalid_evaluation:")
