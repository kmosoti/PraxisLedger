import json
import os
import runpy
import sys
from pathlib import Path

import pytest

from praxisledger.cli import main
from praxisledger.contracts import SCHEMA_NAMES
from praxisledger.ledger import Ledger

REPO_ROOT = Path(__file__).parents[2]
INGESTION_FIXTURES = REPO_ROOT / "fixtures/ingestion"


def test_status_defaults_to_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "praxisledger.project-status/v1"
    assert payload["milestone"] == "bootstrap"
    assert "sqlite-ledger" in payload["planned"]
    assert "sqlite-ledger" not in payload["implemented"]


def test_status_supports_explicit_text(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status", "--format", "text"]) == 0

    output = capsys.readouterr().out
    assert "PraxisLedger 0.1.0.dev0 (bootstrap)" in output
    assert "implemented: contract-inspection, versioned-contracts" in output
    assert "planned: artifact-ingestion, sqlite-ledger" in output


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
