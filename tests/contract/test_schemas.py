import json
from pathlib import Path
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.protocols import Validator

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
    return Draft202012Validator(load_schema(name), format_checker=FormatChecker())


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
