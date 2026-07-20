import json
import runpy
import sys

import pytest

from praxisledger.cli import main
from praxisledger.contracts import SCHEMA_NAMES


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
