import json
from pathlib import Path
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.protocols import Validator
from referencing import Registry, Resource

from praxisledger.contracts import SCHEMA_DRAFT, SCHEMA_NAMES, load_schema

REPO_ROOT = Path(__file__).parents[2]
VALID_FIXTURES = tuple(sorted((REPO_ROOT / "fixtures/contracts/valid").glob("*.json")))
INVALID_FIXTURES = tuple(sorted((REPO_ROOT / "fixtures/contracts/invalid").glob("*.json")))


def _load_json(path: Path) -> dict[str, Any]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _schema_name(path: Path) -> str:
    if path.stem.startswith("entity"):
        return "entity"
    return path.stem


def _validator(name: str) -> Validator:
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema))
        for schema in (load_schema(schema_name) for schema_name in SCHEMA_NAMES)
    )
    return Draft202012Validator(
        load_schema(name), format_checker=FormatChecker(), registry=registry
    )


def test_schema_files_match_public_catalog() -> None:
    schema_files = {path.name for path in (REPO_ROOT / "schemas").glob("*.schema.json")}
    assert schema_files == {f"{name}.schema.json" for name in SCHEMA_NAMES}


@pytest.mark.parametrize("name", SCHEMA_NAMES)
def test_public_schemas_are_valid_draft_2020_12(name: str) -> None:
    schema = load_schema(name)

    Draft202012Validator.check_schema(schema)
    assert schema["$schema"] == SCHEMA_DRAFT
    assert schema["$id"] == f"https://schemas.praxisledger.dev/v1/{name}.schema.json"
    assert schema["properties"]["schema_version"]["const"] == f"praxisledger.{name}/v1"


@pytest.mark.parametrize("fixture", VALID_FIXTURES, ids=lambda path: path.stem)
def test_valid_fixtures_satisfy_their_contract(fixture: Path) -> None:
    errors = list(_validator(_schema_name(fixture)).iter_errors(_load_json(fixture)))
    assert errors == []


@pytest.mark.parametrize("fixture", INVALID_FIXTURES, ids=lambda path: path.stem)
def test_invalid_fixtures_are_rejected(fixture: Path) -> None:
    errors = list(_validator(_schema_name(fixture)).iter_errors(_load_json(fixture)))
    assert errors, f"{fixture.name} unexpectedly satisfied its schema"


def test_ingest_result_accepts_errors_and_binds_success_records_to_operations() -> None:
    validator = _validator("ingest_result")
    failure = {
        "schema_version": "praxisledger.ingest_result/v1",
        "ok": False,
        "operation": "evidence_event",
        "error": {"code": "missing_reference", "message": "artifact is absent"},
    }
    assert list(validator.iter_errors(failure)) == []

    mismatched = _load_json(REPO_ROOT / "fixtures/contracts/valid/ingest_result.json")
    mismatched["operation"] = "evidence_event"
    assert list(validator.iter_errors(mismatched))
