import json

import pytest

from praxisledger import contracts
from praxisledger.contracts import SCHEMA_DRAFT, SCHEMA_NAMES, load_schema, schema_summaries


def test_schema_catalog_is_sorted_and_complete() -> None:
    assert tuple(sorted(SCHEMA_NAMES)) == SCHEMA_NAMES
    summaries = schema_summaries()

    assert tuple(summary.name for summary in summaries) == SCHEMA_NAMES
    assert all(summary.draft == SCHEMA_DRAFT for summary in summaries)
    assert all(
        summary.schema_id.endswith(f"/{summary.name.removesuffix('_v2')}.schema.json")
        for summary in summaries
    )
    assert all(summary.title.startswith("PraxisLedger") for summary in summaries)


def test_load_schema_rejects_unknown_name() -> None:
    with pytest.raises(ValueError, match="unknown schema 'missing'"):
        load_schema("missing")


def test_load_schema_rejects_non_object(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contracts, "_schema_text", lambda _name: json.dumps([]))

    with pytest.raises(ValueError, match="must be a JSON object"):
        load_schema("artifact")
