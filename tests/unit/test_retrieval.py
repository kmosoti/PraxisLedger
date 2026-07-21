import copy
import json
from pathlib import Path
from typing import Any, cast

import pytest

from praxisledger.retrieval import (
    INDEX_CHUNK_CHARACTERS,
    ExactRecord,
    LexicalClause,
    RetrievalFilters,
    RetrievalResourceLimitError,
    RetrievalResult,
    RetrievalStorageError,
    RetrievalValidationError,
    SourceMetadata,
    chunk_text,
    compile_lexical_query,
    exact_hit,
    index_failure_document,
    normalize_text,
    parse_retrieval_request,
    retrieval_failure_document,
)

REPO_ROOT = Path(__file__).parents[2]
VALID_REQUEST = REPO_ROOT / "fixtures/contracts/valid/retrieval_request.json"


def _request() -> dict[str, Any]:
    value: object = json.loads(VALID_REQUEST.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def test_request_parser_preserves_composite_identity_and_closes_grammar() -> None:
    request = parse_retrieval_request(_request())

    assert request.request_id == "ret_bootstrap_evidence"
    assert request.exact[0].kind == "observation"
    assert request.exact[0].event_id == "evt_ingestion_fixture"
    assert request.exact[0].source_ref == ("observation:evt_ingestion_fixture:obs_second_lexically")
    assert request.lexical == LexicalClause(
        match="all", terms=("deterministic",), phrases=("immutable evidence",)
    )
    assert request.filters.event_types == ("test.ingestion",)
    assert request.limit == 10

    missing_event = _request()
    del missing_event["exact"][0]["event_id"]
    with pytest.raises(RetrievalValidationError, match="event_id is required"):
        parse_retrieval_request(missing_event)

    event_with_composite_field = _request()
    event_with_composite_field["exact"] = [
        {
            "kind": "event",
            "id": "evt_ingestion_fixture",
            "event_id": "evt_ingestion_fixture",
        }
    ]
    with pytest.raises(RetrievalValidationError, match="allowed only"):
        parse_retrieval_request(event_with_composite_field)

    unknown = _request()
    unknown["sql"] = "SELECT * FROM observations"
    with pytest.raises(RetrievalValidationError, match="unknown fields"):
        parse_retrieval_request(unknown)


def test_literal_compiler_quotes_injection_shapes_and_enforces_atom_bounds() -> None:
    clause = LexicalClause(
        match="any",
        terms=("alpha",),
        phrases=('beta" OR *', "lexical_fts:gamma NEAR delta"),
    )
    assert compile_lexical_query(clause) == (
        '"alpha" OR "beta"" OR *" OR "lexical_fts:gamma NEAR delta"'
    )

    whitespace_term = _request()
    whitespace_term["lexical"] = {"match": "all", "terms": ["two terms"]}
    with pytest.raises(RetrievalValidationError, match="one literal term"):
        parse_retrieval_request(whitespace_term)

    punctuation_only = _request()
    punctuation_only["lexical"] = {"match": "all", "phrases": ["***"]}
    with pytest.raises(RetrievalValidationError, match="letter or number"):
        parse_retrieval_request(punctuation_only)

    too_many = _request()
    too_many["exact"] = []
    too_many["lexical"] = {
        "match": "any",
        "terms": [f"term{index}" for index in range(32)],
        "phrases": ["one more"],
    }
    with pytest.raises(RetrievalResourceLimitError, match="total atoms"):
        parse_retrieval_request(too_many)


def test_normalization_and_chunking_are_deterministic_without_erasing_text() -> None:
    decomposed = "Cafe\u0301\r\nline two"
    assert normalize_text(decomposed) == "Café\nline two"
    long_text = "a" * INDEX_CHUNK_CHARACTERS + "\r\n" + "b"

    assert chunk_text(long_text) == (
        (0, "a" * INDEX_CHUNK_CHARACTERS),
        (1, "\nb"),
    )
    assert chunk_text(" \n\t") == ()


def test_request_rejects_duplicates_after_unicode_normalization() -> None:
    document = _request()
    document["exact"] = []
    document["lexical"] = {
        "match": "any",
        "terms": ["café", "cafe\u0301"],
    }
    with pytest.raises(RetrievalValidationError, match="unique after normalization"):
        parse_retrieval_request(document)


def test_result_fingerprint_is_self_excluding_and_content_sensitive() -> None:
    record = ExactRecord(
        source_ref="event:evt_example",
        source_kind="event",
        source_id="evt_example",
        event_id=None,
        content='{"event_id":"evt_example"}',
        citations=("event:evt_example",),
        metadata=SourceMetadata(event_type="test.event"),
    )
    hit = exact_hit(record).with_rank(1)
    result = RetrievalResult(
        request_id="ret_example",
        ledger_revision="sha256:" + "1" * 64,
        hits=(hit,),
    )
    first = result.as_dict()
    second = result.as_dict()

    assert first == second
    assert first["result_fingerprint"] == result.result_fingerprint
    changed = copy.deepcopy(first)
    changed["hits"][0]["content"] = "changed"
    assert changed != first
    assert len(result.result_fingerprint) == 71


def test_failure_document_omits_unvalidated_request_identity() -> None:
    error = RetrievalValidationError("bad request")
    assert retrieval_failure_document(error, request_id="not-valid") == {
        "schema_version": "praxisledger.retrieval_result/v1",
        "ok": False,
        "error": {"code": "invalid_request", "message": "bad request"},
    }

    valid_identity = retrieval_failure_document(error, request_id="ret_valid")
    assert valid_identity["request_id"] == "ret_valid"
    assert index_failure_document(RetrievalStorageError("index failed"))["error"] == {
        "code": "storage_failure",
        "message": "index failed",
    }
    assert retrieval_failure_document(RetrievalValidationError(""))["error"]["message"] == (
        "RetrievalValidationError"
    )
    long_message = retrieval_failure_document(RetrievalValidationError("x" * 5_000))["error"][
        "message"
    ]
    assert len(long_message) == 4_096
    assert long_message.endswith("...")


def test_filter_empty_property_and_compiler_direct_bounds() -> None:
    assert RetrievalFilters().is_empty is True
    assert RetrievalFilters(event_types=("test.event",)).is_empty is False

    with pytest.raises(RetrievalValidationError, match="at least one atom"):
        compile_lexical_query(LexicalClause(match="all", terms=(), phrases=()))
    with pytest.raises(RetrievalResourceLimitError, match="compiled lexical query"):
        compile_lexical_query(LexicalClause(match="all", terms=(), phrases=("a" * 256,) * 17))


@pytest.mark.parametrize(
    ("mutate", "message", "error_type"),
    [
        (
            lambda value: value.update(schema_version="praxisledger.retrieval_request/v2"),
            "schema_version",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(limit=True),
            "integer from",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(exact=value["exact"] * 33, lexical=None),
            "more than 32 selectors",
            RetrievalResourceLimitError,
        ),
        (
            lambda value: value.update(exact=[value["exact"][0], value["exact"][0]]),
            "selectors must be unique",
            RetrievalValidationError,
        ),
        (
            lambda value: (value.pop("exact"), value.pop("lexical")),
            "requires exact selectors",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(exact=[{"kind": "table", "id": "anything"}]),
            "kind is not supported",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(lexical={"match": "neither", "terms": ["term"]}),
            "match must be",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(lexical={"match": "all"}),
            "at least one term",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(
                exact=[],
                lexical={"match": "all", "terms": [f"t{index}" for index in range(33)]},
            ),
            "more than 32 values",
            RetrievalResourceLimitError,
        ),
        (
            lambda value: value.update(exact=[], lexical={"match": "all", "terms": [12]}),
            "must be a string",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(exact=[], lexical={"match": "all", "terms": [""]}),
            "1 to 256",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(
                exact=[], lexical={"match": "all", "phrases": ["term\ncontrol"]}
            ),
            "control character",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(
                filters={"event_types": [f"a{index}" for index in range(17)]}
            ),
            "more than 16 values",
            RetrievalResourceLimitError,
        ),
        (
            lambda value: value.update(filters={"event_types": ["test.event", "test.event"]}),
            "must be unique",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(filters=[]),
            "must be an object",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(exact="event:evt_bad"),
            "must be an array",
            RetrievalValidationError,
        ),
        (
            lambda value: value.pop("request_id"),
            "missing required fields",
            RetrievalValidationError,
        ),
        (
            lambda value: value.update(request_id="bad"),
            "invalid value",
            RetrievalValidationError,
        ),
    ],
)
def test_request_parser_rejects_each_closed_boundary(
    mutate: Any, message: str, error_type: type[Exception]
) -> None:
    document = _request()
    mutate(document)
    if document.get("lexical") is None:
        document.pop("lexical", None)
    with pytest.raises(error_type, match=message):
        parse_retrieval_request(document)
