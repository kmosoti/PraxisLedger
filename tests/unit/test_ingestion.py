import copy
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from praxisledger.ingestion import (
    MAX_ARTIFACT_REFERENCES,
    MAX_ENTITY_REFERENCES_PER_OBSERVATION,
    MAX_JSON_DEPTH,
    MAX_JSON_DOCUMENT_BYTES,
    MAX_JSON_NODES,
    MAX_OBSERVATION_BODY_CHARACTERS,
    MAX_OBSERVATIONS,
    MAX_TOTAL_REFERENCES,
    ArtifactDigestMismatchError,
    ArtifactRecord,
    EvidenceEventRecord,
    IngestionConflictError,
    IngestionPayloadTooLargeError,
    IngestionValidationError,
    IngestReceipt,
    MissingReferenceError,
    UnsupportedSchemaVersionError,
    UnsupportedStorageEncodingError,
    canonical_record_fingerprint,
    ingestion_failure_document,
    parse_json_document,
    validate_artifact_document,
    validate_artifact_input,
    validate_event_document,
)

REPO_ROOT = Path(__file__).parents[2]
INGESTION_FIXTURES = REPO_ROOT / "fixtures/ingestion"
CONTRACT_FIXTURES = REPO_ROOT / "fixtures/contracts"


def _load(path: Path) -> dict[str, Any]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _artifact() -> dict[str, Any]:
    return _load(INGESTION_FIXTURES / "artifact-v1.json")


def _event() -> dict[str, Any]:
    return _load(INGESTION_FIXTURES / "evidence-event-v1.json")


def _content() -> bytes:
    return (INGESTION_FIXTURES / "artifact-v1.txt").read_bytes()


def test_artifact_and_event_fixtures_canonicalize_without_losing_source_order() -> None:
    artifact_document = _artifact()
    artifact = validate_artifact_input(artifact_document, _content())

    assert artifact.as_dict() == artifact_document
    assert artifact.digest.endswith("a8052c882")
    assert artifact.provenance.source_uri == "file:fixtures/ingestion/artifact-v1.txt"
    assert canonical_record_fingerprint(artifact).startswith("sha256:")

    event = validate_event_document(_event())
    assert event.observed_at == "2026-07-21T14:00:00-05:00"
    assert [item.observation_id for item in event.observations] == [
        "obs_second_lexically",
        "obs_first_lexically",
    ]
    assert event.as_dict()["observations"][0]["entity_ids"] == []
    assert event.as_dict()["observations"][1]["attributes"] == {"ordinal": 1}


def test_existing_public_contract_fixtures_share_the_runtime_structural_boundary() -> None:
    artifact = validate_artifact_document(_load(CONTRACT_FIXTURES / "valid/artifact.json"))
    event = validate_event_document(_load(CONTRACT_FIXTURES / "valid/evidence_event.json"))

    assert artifact.schema_version == "praxisledger.artifact/v1"
    assert event.schema_version == "praxisledger.evidence_event/v1"

    with pytest.raises(IngestionValidationError):
        validate_artifact_document(_load(CONTRACT_FIXTURES / "invalid/artifact.json"))
    with pytest.raises(IngestionValidationError):
        validate_event_document(_load(CONTRACT_FIXTURES / "invalid/evidence_event.json"))


def test_receipts_and_failures_have_stable_versioned_json() -> None:
    artifact = validate_artifact_input(_artifact(), _content())
    receipt = IngestReceipt(operation="artifact", disposition="created", record=artifact)

    payload = receipt.as_dict()
    assert payload["schema_version"] == "praxisledger.ingest_result/v1"
    assert payload["ok"] is True
    assert payload["record_id"] == artifact.digest
    assert payload["record"] == artifact.as_dict()
    assert payload["record_fingerprint"] == canonical_record_fingerprint(artifact)
    assert receipt.as_dict() == payload
    assert payload == _load(CONTRACT_FIXTURES / "valid/ingest_result.json")

    conflict = ingestion_failure_document(
        "artifact", IngestionConflictError("stable identity conflict")
    )
    missing = ingestion_failure_document(
        "evidence_event", MissingReferenceError("missing artifact")
    )
    assert conflict == {
        "schema_version": "praxisledger.ingest_result/v1",
        "ok": False,
        "operation": "artifact",
        "error": {"code": "conflict", "message": "stable identity conflict"},
    }
    assert missing["error"]["code"] == "missing_reference"
    bounded = ingestion_failure_document("artifact", IngestionConflictError("x" * 5_000))
    assert len(bounded["error"]["message"]) == 4_096
    assert bounded["error"]["message"].endswith("...")

    event = validate_event_document(_event())
    with pytest.raises(TypeError, match="wrong canonical record"):
        IngestReceipt(operation="artifact", disposition="created", record=event)
    with pytest.raises(TypeError, match="artifact or evidence-event"):
        canonical_record_fingerprint(cast(ArtifactRecord | EvidenceEventRecord, object()))


@pytest.mark.parametrize(
    ("change", "error_type"),
    [
        (
            lambda value: value.update(schema_version="praxisledger.artifact/v2"),
            UnsupportedSchemaVersionError,
        ),
        (lambda value: value.update(extra=True), IngestionValidationError),
        (lambda value: value.update(media_type="not-a-media-type"), IngestionValidationError),
        (lambda value: value.update(original_byte_size=True), IngestionValidationError),
        (lambda value: value.update(original_byte_size=33), IngestionValidationError),
        (lambda value: value.update(stored_byte_size=31), IngestionValidationError),
        (lambda value: value.update(storage_encoding="zstd"), UnsupportedStorageEncodingError),
        (lambda value: value.update(storage_encoding="brotli"), IngestionValidationError),
        (lambda value: value.update(created_at="2026-99-99T00:00:00Z"), IngestionValidationError),
    ],
)
def test_artifact_rejects_contract_and_application_boundaries_before_storage(
    change, error_type: type[Exception]
) -> None:
    document = _artifact()
    change(document)

    with pytest.raises(error_type):
        validate_artifact_input(document, _content())


def test_artifact_rejects_digest_mismatch_non_json_metadata_and_content_bounds() -> None:
    document = _artifact()
    document["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ArtifactDigestMismatchError, match="content digest"):
        validate_artifact_input(document, _content())

    document = _artifact()
    document["metadata"] = {"not_json": (1, 2)}
    with pytest.raises(IngestionValidationError, match="not a JSON value"):
        validate_artifact_input(document, _content())

    with pytest.raises(IngestionPayloadTooLargeError, match="content contains"):
        validate_artifact_input(_artifact(), _content(), max_artifact_bytes=31)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update(schema_version="praxisledger.evidence_event/v2"),
        lambda value: value.update(recorded_at="2026-07-21T18:59:59Z"),
        lambda value: value.update(observed_at="not-a-time"),
        lambda value: value.update(event_id="event_invalid"),
        lambda value: value.update(event_type="Invalid Type"),
        lambda value: value["source"].update(extra="unknown"),
        lambda value: value["observations"].append(copy.deepcopy(value["observations"][0])),
        lambda value: value["artifact_digests"].append(value["artifact_digests"][0]),
        lambda value: value["observations"][0].update(entity_ids=["entity_invalid"]),
    ],
)
def test_event_rejects_schema_time_identity_and_uniqueness_boundaries(mutate) -> None:
    document = _event()
    mutate(document)

    with pytest.raises(IngestionValidationError):
        validate_event_document(document)


def test_event_rejects_explicit_resource_bounds() -> None:
    document = _event()
    template = document["observations"][0]
    document["observations"] = [
        {**template, "observation_id": f"obs_{index}"} for index in range(MAX_OBSERVATIONS + 1)
    ]
    with pytest.raises(IngestionPayloadTooLargeError, match="observations must contain"):
        validate_event_document(document)

    document = _event()
    document["artifact_digests"] = [
        f"sha256:{index:064x}" for index in range(MAX_ARTIFACT_REFERENCES + 1)
    ]
    with pytest.raises(IngestionPayloadTooLargeError, match="artifact_digests"):
        validate_event_document(document)

    document = _event()
    document["observations"][0]["body"] = "x" * (MAX_OBSERVATION_BODY_CHARACTERS + 1)
    with pytest.raises(IngestionValidationError, match="body must contain"):
        validate_event_document(document)


def test_document_parser_rejects_ambiguous_and_unbounded_json() -> None:
    with pytest.raises(IngestionValidationError, match="duplicate object key"):
        parse_json_document(b'{"schema_version":"x","schema_version":"y"}')
    with pytest.raises(IngestionValidationError, match="non-JSON number"):
        parse_json_document(b'{"value":NaN}')
    with pytest.raises(IngestionValidationError, match="UTF-8 JSON"):
        parse_json_document(b"\xff")
    with pytest.raises(IngestionValidationError, match="JSON object"):
        parse_json_document(b"[]")
    with pytest.raises(IngestionPayloadTooLargeError, match="contains"):
        parse_json_document(b" " * (MAX_JSON_DOCUMENT_BYTES + 1))
    deeply_nested_json = (
        b'{"value":' + (b"[" * (MAX_JSON_DEPTH + 1)) + b"0" + (b"]" * (MAX_JSON_DEPTH + 1)) + b"}"
    )
    with pytest.raises(IngestionPayloadTooLargeError, match="nesting depth"):
        parse_json_document(deeply_nested_json)
    many_node_json = b'{"values":[' + (b"0," * MAX_JSON_NODES) + b"0]}"
    with pytest.raises(IngestionPayloadTooLargeError, match="JSON values"):
        parse_json_document(many_node_json)

    nested: object = "leaf"
    for _ in range(MAX_JSON_DEPTH + 1):
        nested = [nested]
    document = _artifact()
    document["metadata"] = {"nested": nested}
    with pytest.raises(IngestionPayloadTooLargeError, match="nesting depth"):
        validate_artifact_document(document)


def test_non_finite_metadata_and_empty_required_strings_are_rejected() -> None:
    artifact = _artifact()
    artifact["metadata"] = {"value": float("inf")}
    with pytest.raises(IngestionValidationError, match="finite JSON number"):
        validate_artifact_document(artifact)

    event = _event()
    event["source"]["system"] = ""
    with pytest.raises(IngestionValidationError, match="1 to 255"):
        validate_event_document(event)


def test_optional_fields_canonicalize_to_explicit_empty_collections() -> None:
    artifact = _artifact()
    del artifact["metadata"]
    del artifact["provenance"]["source_uri"]
    del artifact["provenance"]["producer"]
    artifact_record = validate_artifact_input(artifact, _content())
    assert artifact_record.as_dict()["metadata"] == {}
    assert artifact_record.provenance.as_dict() == {
        "source_type": "file",
        "ingested_at": "2026-07-21T14:00:01Z",
    }

    event = _event()
    del event["artifact_digests"]
    del event["metadata"]
    del event["source"]["producer"]
    del event["source"]["source_event_id"]
    for observation in event["observations"]:
        observation.pop("attributes", None)
    event_record = validate_event_document(event)
    assert event_record.source.as_dict() == {"system": "praxisledger-fixtures"}
    assert event_record.artifact_digests == ()
    assert event_record.as_dict()["metadata"] == {}
    assert all(item.attributes_json == "{}" for item in event_record.observations)

    leap_second = _event()
    leap_second["observed_at"] = "2026-12-31T23:59:60Z"
    leap_second["recorded_at"] = "2027-01-01T00:00:00Z"
    assert validate_event_document(leap_second).observed_at.endswith("23:59:60Z")


def test_validator_rejects_type_source_size_and_container_boundaries() -> None:
    with pytest.raises(TypeError, match="JSON input must be bytes"):
        parse_json_document(cast(bytes, "not bytes"))
    with pytest.raises(TypeError, match="content must be bytes"):
        validate_artifact_input(_artifact(), cast(bytes, bytearray(_content())))
    with pytest.raises(IngestionValidationError, match="JSON object"):
        validate_event_document(cast(Mapping[str, object], []))

    artifact = _artifact()
    artifact["original_byte_size"] = -1
    with pytest.raises(IngestionPayloadTooLargeError, match="between 0"):
        validate_artifact_document(artifact)

    artifact = _artifact()
    artifact["provenance"]["source_type"] = "unknown"
    with pytest.raises(IngestionValidationError, match="source_type"):
        validate_artifact_document(artifact)

    event = _event()
    event["source"] = []
    with pytest.raises(IngestionValidationError, match="source must be a JSON object"):
        validate_event_document(event)

    event = _event()
    event["observations"] = {}
    with pytest.raises(IngestionValidationError, match="observations must be a JSON array"):
        validate_event_document(event)

    event = _event()
    event["event_id"] = 7
    with pytest.raises(IngestionValidationError, match="event_id must be a string"):
        validate_event_document(event)


def test_json_tree_bounds_cover_nodes_keys_encoding_and_canonical_bytes() -> None:
    artifact = _artifact()
    artifact["metadata"] = {"nodes": [None] * (MAX_JSON_NODES + 1)}
    with pytest.raises(IngestionPayloadTooLargeError, match="JSON values"):
        validate_artifact_document(artifact)

    artifact = _artifact()
    artifact["metadata"] = {1: "non-string"}
    with pytest.raises(IngestionValidationError, match="non-string object key"):
        validate_artifact_document(artifact)

    artifact = _artifact()
    artifact["metadata"] = {"surrogate": "\ud800"}
    with pytest.raises(IngestionValidationError, match="canonical JSON"):
        validate_artifact_document(artifact)

    artifact = _artifact()
    artifact["metadata"] = {"large": "x" * MAX_JSON_DOCUMENT_BYTES}
    with pytest.raises(IngestionPayloadTooLargeError, match="canonical JSON contains"):
        validate_artifact_document(artifact)


def test_event_reference_aggregate_and_per_observation_bounds() -> None:
    event = _event()
    event["observations"][0]["entity_ids"] = [
        f"ent_{index}" for index in range(MAX_ENTITY_REFERENCES_PER_OBSERVATION + 1)
    ]
    with pytest.raises(IngestionPayloadTooLargeError, match="entity_ids"):
        validate_event_document(event)

    event = _event()
    template = event["observations"][0]
    entity_ids = [f"ent_{index}" for index in range(10)]
    event["observations"] = [
        {**template, "observation_id": f"obs_{index}", "entity_ids": entity_ids}
        for index in range(MAX_OBSERVATIONS)
    ]
    event["artifact_digests"] = ["sha256:" + "f" * 64]
    assert MAX_OBSERVATIONS * len(entity_ids) + 1 > MAX_TOTAL_REFERENCES
    with pytest.raises(IngestionPayloadTooLargeError, match="references; limit"):
        validate_event_document(event)


def test_defensive_record_and_error_rendering_reject_impossible_internal_values() -> None:
    artifact = validate_artifact_input(_artifact(), _content())
    with pytest.raises(RuntimeError, match="not an object"):
        replace(artifact, _metadata_json="[]").as_dict()

    failure = ingestion_failure_document("artifact", IngestionConflictError(""))
    assert failure["error"]["message"] == "conflict"
