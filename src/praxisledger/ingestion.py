"""Typed, bounded canonical records for artifact and evidence-event ingestion."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, ClassVar, Final, Literal, cast

from praxisledger.artifacts import DEFAULT_MAX_ARTIFACT_BYTES, digest_bytes

ARTIFACT_SCHEMA_VERSION: Final = "praxisledger.artifact/v1"
EVIDENCE_EVENT_SCHEMA_VERSION: Final = "praxisledger.evidence_event/v1"
INGEST_RESULT_SCHEMA_VERSION: Final = "praxisledger.ingest_result/v1"

MAX_JSON_DOCUMENT_BYTES: Final = 1024 * 1024
MAX_JSON_DEPTH: Final = 32
MAX_JSON_NODES: Final = 100_000
MAX_OBSERVATIONS: Final = 1_000
MAX_ARTIFACT_REFERENCES: Final = 1_000
MAX_ENTITY_REFERENCES_PER_OBSERVATION: Final = 1_000
MAX_TOTAL_REFERENCES: Final = 10_000
MAX_OBSERVATION_BODY_CHARACTERS: Final = 256 * 1024

INGEST_EXIT_VALIDATION: Final = 3
INGEST_EXIT_CONFLICT: Final = 4
INGEST_EXIT_STORAGE: Final = 5

_DIGEST_PATTERN: Final = re.compile(r"sha256:[0-9a-f]{64}")
_EVENT_ID_PATTERN: Final = re.compile(r"evt_[a-z0-9][a-z0-9._-]{0,127}")
_OBSERVATION_ID_PATTERN: Final = re.compile(r"obs_[a-z0-9][a-z0-9._-]{0,127}")
_ENTITY_ID_PATTERN: Final = re.compile(r"ent_[a-z0-9][a-z0-9._-]{0,127}")
_TYPE_NAME_PATTERN: Final = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*")
_MEDIA_TYPE_PATTERN: Final = re.compile(r"[^\s/]+/[^\s/]+")
_RFC3339_PATTERN: Final = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})"
)
_SOURCE_TYPES: Final = frozenset({"document", "event", "file", "generated", "log", "other"})

type IngestOperation = Literal["artifact", "evidence_event"]
type IngestDisposition = Literal["created", "existing", "recovered"]


class IngestionError(RuntimeError):
    """Base class for stable, user-actionable ingestion failures."""

    code: ClassVar[str] = "ingestion_failure"
    exit_code: ClassVar[int] = INGEST_EXIT_STORAGE


class IngestionValidationError(IngestionError, ValueError):
    """Raised when an input does not satisfy the accepted v1 boundary."""

    code = "invalid_document"
    exit_code = INGEST_EXIT_VALIDATION


class UnsupportedSchemaVersionError(IngestionValidationError):
    """Raised when an input names an unsupported wire contract."""

    code = "unsupported_schema_version"


class IngestionPayloadTooLargeError(IngestionValidationError):
    """Raised before untrusted input exceeds a declared resource bound."""

    code = "unsafe_payload_size"


class ArtifactDigestMismatchError(IngestionValidationError):
    """Raised when artifact bytes do not match their declared identity."""

    code = "digest_mismatch"


class UnsupportedStorageEncodingError(IngestionValidationError):
    """Raised for schema-valid encodings not implemented by this milestone."""

    code = "unsupported_storage_encoding"


class IngestionInputError(IngestionValidationError):
    """Raised when a CLI input file cannot be read safely."""

    code = "input_io"


class IngestionConflictError(IngestionError):
    """Raised when a stable identifier is reused for different content."""

    code = "conflict"
    exit_code = INGEST_EXIT_CONFLICT


class MissingReferenceError(IngestionError):
    """Raised when an event names an artifact or entity that is not canonical."""

    code = "missing_reference"
    exit_code = INGEST_EXIT_CONFLICT


class IngestionStorageError(IngestionError):
    """Raised when durable storage cannot complete or verify an operation."""

    code = "storage_failure"


@dataclass(frozen=True, slots=True)
class ArtifactProvenance:
    """Canonical artifact provenance."""

    source_type: str
    ingested_at: str
    source_uri: str | None = None
    producer: str | None = None

    def as_dict(self) -> dict[str, str]:
        result = {"source_type": self.source_type, "ingested_at": self.ingested_at}
        if self.source_uri is not None:
            result["source_uri"] = self.source_uri
        if self.producer is not None:
            result["producer"] = self.producer
        return result


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    """Immutable canonical artifact metadata stored beside original bytes."""

    digest: str
    media_type: str
    original_byte_size: int
    stored_byte_size: int
    storage_encoding: Literal["identity"]
    created_at: str
    provenance: ArtifactProvenance
    _metadata_json: str = field(repr=False)

    @property
    def schema_version(self) -> str:
        return ARTIFACT_SCHEMA_VERSION

    @property
    def metadata_json(self) -> str:
        """Return canonical metadata JSON for persistence adapters."""

        return self._metadata_json

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "digest": self.digest,
            "media_type": self.media_type,
            "original_byte_size": self.original_byte_size,
            "stored_byte_size": self.stored_byte_size,
            "storage_encoding": self.storage_encoding,
            "created_at": self.created_at,
            "provenance": self.provenance.as_dict(),
            "metadata": _decode_object(self._metadata_json),
        }


@dataclass(frozen=True, slots=True)
class EventSource:
    """Canonical source identity for an evidence event."""

    system: str
    producer: str | None = None
    source_event_id: str | None = None

    def as_dict(self) -> dict[str, str]:
        result = {"system": self.system}
        if self.producer is not None:
            result["producer"] = self.producer
        if self.source_event_id is not None:
            result["source_event_id"] = self.source_event_id
        return result


@dataclass(frozen=True, slots=True)
class ObservationRecord:
    """One immutable inline observation in caller order."""

    observation_id: str
    kind: str
    body: str
    entity_ids: tuple[str, ...]
    _attributes_json: str = field(repr=False)

    @property
    def attributes_json(self) -> str:
        """Return canonical attributes JSON for persistence adapters."""

        return self._attributes_json

    def as_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "kind": self.kind,
            "body": self.body,
            "entity_ids": list(self.entity_ids),
            "attributes": _decode_object(self._attributes_json),
        }


@dataclass(frozen=True, slots=True)
class EvidenceEventRecord:
    """Immutable canonical evidence-event append boundary."""

    event_id: str
    event_type: str
    observed_at: str
    recorded_at: str
    source: EventSource
    artifact_digests: tuple[str, ...]
    observations: tuple[ObservationRecord, ...]
    _metadata_json: str = field(repr=False)

    @property
    def schema_version(self) -> str:
        return EVIDENCE_EVENT_SCHEMA_VERSION

    @property
    def metadata_json(self) -> str:
        """Return canonical metadata JSON for persistence adapters."""

        return self._metadata_json

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "observed_at": self.observed_at,
            "recorded_at": self.recorded_at,
            "source": self.source.as_dict(),
            "artifact_digests": list(self.artifact_digests),
            "observations": [observation.as_dict() for observation in self.observations],
            "metadata": _decode_object(self._metadata_json),
        }


type CanonicalRecord = ArtifactRecord | EvidenceEventRecord


@dataclass(frozen=True, slots=True)
class IngestReceipt:
    """Versioned success result shared by the SDK and CLI."""

    operation: IngestOperation
    disposition: IngestDisposition
    record: CanonicalRecord

    def __post_init__(self) -> None:
        expected = ArtifactRecord if self.operation == "artifact" else EvidenceEventRecord
        if not isinstance(self.record, expected):
            raise TypeError(f"{self.operation} receipt has the wrong canonical record type")

    @property
    def record_id(self) -> str:
        if isinstance(self.record, ArtifactRecord):
            return self.record.digest
        return self.record.event_id

    @property
    def record_fingerprint(self) -> str:
        return canonical_record_fingerprint(self.record)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": INGEST_RESULT_SCHEMA_VERSION,
            "ok": True,
            "operation": self.operation,
            "disposition": self.disposition,
            "record_id": self.record_id,
            "record_fingerprint": self.record_fingerprint,
            "record": self.record.as_dict(),
        }


def ingestion_failure_document(operation: IngestOperation, error: IngestionError) -> dict[str, Any]:
    """Return the public JSON failure branch for a stable ingestion error."""

    message = str(error) or error.code
    if len(message) > 4_096:
        message = f"{message[:4_093]}..."
    return {
        "schema_version": INGEST_RESULT_SCHEMA_VERSION,
        "ok": False,
        "operation": operation,
        "error": {"code": error.code, "message": message},
    }


def parse_json_document(data: bytes, *, source: str = "document") -> dict[str, Any]:
    """Parse one bounded UTF-8 JSON object while rejecting duplicate keys and constants."""

    if not isinstance(data, bytes):
        raise TypeError("JSON input must be bytes")
    if len(data) > MAX_JSON_DOCUMENT_BYTES:
        raise IngestionPayloadTooLargeError(
            f"{source} contains {len(data)} bytes; limit is {MAX_JSON_DOCUMENT_BYTES}"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise IngestionValidationError(
            f"{source} is not a valid bounded UTF-8 JSON document"
        ) from error
    _preflight_json_tree(text, source)

    def object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise IngestionValidationError(f"{source} has duplicate object key {key!r}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise IngestionValidationError(f"{source} contains non-JSON number {value}")

    try:
        value: object = json.loads(
            text,
            object_pairs_hook=object_pairs,
            parse_constant=reject_constant,
        )
    except IngestionError:
        raise
    except (RecursionError, json.JSONDecodeError, ValueError) as error:
        raise IngestionValidationError(
            f"{source} is not a valid bounded UTF-8 JSON document"
        ) from error
    if not isinstance(value, dict):
        raise IngestionValidationError(f"{source} must be a JSON object")
    return _normalize_document(cast(dict[str, object], value), source)


def _json_tokens(text: str) -> Iterator[str]:
    index = 0
    while index < len(text):
        character = text[index]
        if character in " \t\n\r":
            index += 1
            continue
        if character == '"':
            index += 1
            while index < len(text):
                character = text[index]
                if character == "\\":
                    index += 2
                    continue
                index += 1
                if character == '"':
                    break
            yield "string"
            continue
        if character in "{}[]:,":
            yield character
            index += 1
            continue
        start = index
        while index < len(text) and text[index] not in ' \t\n\r{}[]:,"':
            index += 1
        if index == start:
            index += 1
        yield "primitive"


def _preflight_json_tree(text: str, source: str) -> None:
    stack: list[tuple[Literal["array", "object"], str]] = []
    root_state = "value"
    nodes = 0

    def consume_value(token: str, depth: int) -> bool:
        nonlocal nodes
        if token not in {"string", "primitive", "{", "["}:
            return False
        if depth > MAX_JSON_DEPTH:
            raise IngestionPayloadTooLargeError(f"{source} nesting depth exceeds {MAX_JSON_DEPTH}")
        nodes += 1
        if nodes > MAX_JSON_NODES:
            raise IngestionPayloadTooLargeError(
                f"{source} contains more than {MAX_JSON_NODES} JSON values"
            )
        if token == "{":
            stack.append(("object", "key_or_end"))
        elif token == "[":
            stack.append(("array", "value_or_end"))
        return True

    for token in _json_tokens(text):
        if not stack:
            if root_state != "value":
                return
            root_state = "done"
            if not consume_value(token, 0):
                return
            continue

        kind, state = stack[-1]
        if kind == "object":
            if state == "key_or_end":
                if token == "}":
                    stack.pop()
                elif token == "string":
                    stack[-1] = (kind, "colon")
                else:
                    return
            elif state == "colon":
                if token != ":":
                    return
                stack[-1] = (kind, "value")
            elif state == "value":
                stack[-1] = (kind, "comma_or_end")
                if not consume_value(token, len(stack)):
                    return
            elif token == ",":
                stack[-1] = (kind, "key_or_end")
            elif token == "}":
                stack.pop()
            else:
                return
        elif state == "value_or_end":
            if token == "]":
                stack.pop()
            else:
                stack[-1] = (kind, "comma_or_end")
                if not consume_value(token, len(stack)):
                    return
        elif token == ",":
            stack[-1] = (kind, "value_or_end")
        elif token == "]":
            stack.pop()
        else:
            return


def validate_artifact_document(
    document: Mapping[str, object],
    *,
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> ArtifactRecord:
    """Validate and canonicalize one artifact-v1 metadata document."""

    root = _normalize_document(document, "artifact")
    _require_keys(
        root,
        {
            "schema_version",
            "digest",
            "media_type",
            "original_byte_size",
            "stored_byte_size",
            "storage_encoding",
            "created_at",
            "provenance",
        },
        {"metadata"},
        "artifact",
    )
    version = _require_string(root["schema_version"], "artifact.schema_version")
    if version != ARTIFACT_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"artifact.schema_version must be {ARTIFACT_SCHEMA_VERSION!r}"
        )
    digest = _require_pattern(root["digest"], _DIGEST_PATTERN, "artifact.digest")
    media_type = _require_string(root["media_type"], "artifact.media_type")
    if not 3 <= len(media_type) <= 255 or _MEDIA_TYPE_PATTERN.fullmatch(media_type) is None:
        raise IngestionValidationError("artifact.media_type must be a valid bounded media type")
    original_byte_size = _require_bounded_size(
        root["original_byte_size"], "artifact.original_byte_size", max_artifact_bytes
    )
    stored_byte_size = _require_bounded_size(
        root["stored_byte_size"], "artifact.stored_byte_size", max_artifact_bytes
    )
    encoding = _require_string(root["storage_encoding"], "artifact.storage_encoding")
    if encoding == "zstd":
        raise UnsupportedStorageEncodingError("artifact storage encoding 'zstd' is not implemented")
    if encoding != "identity":
        raise IngestionValidationError("artifact.storage_encoding must be 'identity' or 'zstd'")
    created_at, _ = _require_timestamp(root["created_at"], "artifact.created_at")

    provenance_document = _require_object(root["provenance"], "artifact.provenance")
    _require_keys(
        provenance_document,
        {"source_type", "ingested_at"},
        {"source_uri", "producer"},
        "artifact.provenance",
    )
    source_type = _require_string(
        provenance_document["source_type"], "artifact.provenance.source_type"
    )
    if source_type not in _SOURCE_TYPES:
        raise IngestionValidationError("artifact.provenance.source_type is not supported by v1")
    ingested_at, _ = _require_timestamp(
        provenance_document["ingested_at"], "artifact.provenance.ingested_at"
    )
    source_uri = _optional_bounded_string(
        provenance_document, "source_uri", 2_048, "artifact.provenance.source_uri"
    )
    producer = _optional_bounded_string(
        provenance_document, "producer", 255, "artifact.provenance.producer"
    )
    metadata = _require_object(root.get("metadata", {}), "artifact.metadata")

    return ArtifactRecord(
        digest=digest,
        media_type=media_type,
        original_byte_size=original_byte_size,
        stored_byte_size=stored_byte_size,
        storage_encoding="identity",
        created_at=created_at,
        provenance=ArtifactProvenance(
            source_type=source_type,
            ingested_at=ingested_at,
            source_uri=source_uri,
            producer=producer,
        ),
        _metadata_json=_compact_json(metadata),
    )


def validate_artifact_input(
    document: Mapping[str, object],
    content: bytes,
    *,
    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
) -> ArtifactRecord:
    """Validate artifact metadata and bind it to the supplied original bytes."""

    if not isinstance(content, bytes):
        raise TypeError("artifact content must be bytes")
    if len(content) > max_artifact_bytes:
        raise IngestionPayloadTooLargeError(
            f"artifact content contains {len(content)} bytes; limit is {max_artifact_bytes}"
        )
    record = validate_artifact_document(document, max_artifact_bytes=max_artifact_bytes)
    actual_digest = digest_bytes(content)
    if record.digest != actual_digest:
        raise ArtifactDigestMismatchError(
            f"artifact.digest declares {record.digest}, but content digest is {actual_digest}"
        )
    if record.original_byte_size != len(content):
        raise IngestionValidationError(
            "artifact.original_byte_size does not match the supplied original bytes"
        )
    if record.stored_byte_size != len(content):
        raise IngestionValidationError(
            "artifact.stored_byte_size must equal the supplied byte size for identity storage"
        )
    return record


def validate_event_document(document: Mapping[str, object]) -> EvidenceEventRecord:
    """Validate and canonicalize one evidence_event-v1 document."""

    root = _normalize_document(document, "event")
    _require_keys(
        root,
        {
            "schema_version",
            "event_id",
            "event_type",
            "observed_at",
            "recorded_at",
            "source",
            "observations",
        },
        {"artifact_digests", "metadata"},
        "event",
    )
    version = _require_string(root["schema_version"], "event.schema_version")
    if version != EVIDENCE_EVENT_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"event.schema_version must be {EVIDENCE_EVENT_SCHEMA_VERSION!r}"
        )
    event_id = _require_pattern(root["event_id"], _EVENT_ID_PATTERN, "event.event_id")
    event_type = _require_type_name(root["event_type"], "event.event_type")
    observed_at, observed_instant = _require_timestamp(root["observed_at"], "event.observed_at")
    recorded_at, recorded_instant = _require_timestamp(root["recorded_at"], "event.recorded_at")
    if recorded_instant < observed_instant:
        raise IngestionValidationError("event.recorded_at must not be before event.observed_at")

    source_document = _require_object(root["source"], "event.source")
    _require_keys(
        source_document,
        {"system"},
        {"producer", "source_event_id"},
        "event.source",
    )
    system = _require_bounded_string(source_document["system"], 255, "event.source.system")
    producer = _optional_bounded_string(source_document, "producer", 255, "event.source.producer")
    source_event_id = _optional_bounded_string(
        source_document, "source_event_id", 255, "event.source.source_event_id"
    )

    artifact_values = _require_list(root.get("artifact_digests", []), "event.artifact_digests")
    if len(artifact_values) > MAX_ARTIFACT_REFERENCES:
        raise IngestionPayloadTooLargeError(
            f"event.artifact_digests must contain at most {MAX_ARTIFACT_REFERENCES} values"
        )
    artifact_digests = tuple(
        _require_pattern(value, _DIGEST_PATTERN, f"event.artifact_digests[{index}]")
        for index, value in enumerate(artifact_values)
    )
    _require_unique(artifact_digests, "event.artifact_digests")

    observation_values = _require_list(root["observations"], "event.observations")
    if not observation_values:
        raise IngestionValidationError("event.observations must contain at least one value")
    if len(observation_values) > MAX_OBSERVATIONS:
        raise IngestionPayloadTooLargeError(
            f"event.observations must contain at most {MAX_OBSERVATIONS} values"
        )
    observations: list[ObservationRecord] = []
    total_references = len(artifact_digests)
    for index, value in enumerate(observation_values):
        path = f"event.observations[{index}]"
        item = _require_object(value, path)
        _require_keys(
            item,
            {"observation_id", "kind", "body"},
            {"entity_ids", "attributes"},
            path,
        )
        observation_id = _require_pattern(
            item["observation_id"], _OBSERVATION_ID_PATTERN, f"{path}.observation_id"
        )
        kind = _require_type_name(item["kind"], f"{path}.kind")
        body = _require_bounded_string(
            item["body"], MAX_OBSERVATION_BODY_CHARACTERS, f"{path}.body"
        )
        entity_values = _require_list(item.get("entity_ids", []), f"{path}.entity_ids")
        if len(entity_values) > MAX_ENTITY_REFERENCES_PER_OBSERVATION:
            raise IngestionPayloadTooLargeError(
                f"{path}.entity_ids must contain at most "
                f"{MAX_ENTITY_REFERENCES_PER_OBSERVATION} values"
            )
        entity_ids = tuple(
            _require_pattern(entity, _ENTITY_ID_PATTERN, f"{path}.entity_ids[{entity_index}]")
            for entity_index, entity in enumerate(entity_values)
        )
        _require_unique(entity_ids, f"{path}.entity_ids")
        total_references += len(entity_ids)
        attributes = _require_object(item.get("attributes", {}), f"{path}.attributes")
        observations.append(
            ObservationRecord(
                observation_id=observation_id,
                kind=kind,
                body=body,
                entity_ids=entity_ids,
                _attributes_json=_compact_json(attributes),
            )
        )
    _require_unique(
        tuple(observation.observation_id for observation in observations),
        "event.observations observation_id",
    )
    if total_references > MAX_TOTAL_REFERENCES:
        raise IngestionPayloadTooLargeError(
            f"event contains {total_references} references; limit is {MAX_TOTAL_REFERENCES}"
        )
    metadata = _require_object(root.get("metadata", {}), "event.metadata")

    return EvidenceEventRecord(
        event_id=event_id,
        event_type=event_type,
        observed_at=observed_at,
        recorded_at=recorded_at,
        source=EventSource(
            system=system,
            producer=producer,
            source_event_id=source_event_id,
        ),
        artifact_digests=artifact_digests,
        observations=tuple(observations),
        _metadata_json=_compact_json(metadata),
    )


def canonical_record_fingerprint(record: CanonicalRecord) -> str:
    """Fingerprint the exact canonical JSON record contained in a receipt."""

    if not isinstance(record, (ArtifactRecord, EvidenceEventRecord)):
        raise TypeError("record must be an artifact or evidence-event record")
    body = _compact_json(record.as_dict()).encode("utf-8")
    return f"sha256:{hashlib.sha256(body).hexdigest()}"


def _normalize_document(document: Mapping[str, object], path: str) -> dict[str, Any]:
    if not isinstance(document, Mapping):
        raise IngestionValidationError(f"{path} must be a JSON object")
    root = dict(document)
    stack: list[tuple[object, int, str]] = [(root, 0, path)]
    nodes = 0
    while stack:
        value, depth, value_path = stack.pop()
        nodes += 1
        if nodes > MAX_JSON_NODES:
            raise IngestionPayloadTooLargeError(
                f"{path} contains more than {MAX_JSON_NODES} JSON values"
            )
        if depth > MAX_JSON_DEPTH:
            raise IngestionPayloadTooLargeError(f"{path} nesting depth exceeds {MAX_JSON_DEPTH}")
        if isinstance(value, dict):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise IngestionValidationError(f"{value_path} has a non-string object key")
                stack.append((child, depth + 1, f"{value_path}.{key}"))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                stack.append((child, depth + 1, f"{value_path}[{index}]"))
        elif value is None or isinstance(value, (str, bool)) or type(value) is int:
            continue
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise IngestionValidationError(f"{value_path} must be a finite JSON number")
        else:
            raise IngestionValidationError(f"{value_path} is not a JSON value")
    try:
        canonical = _compact_json(root)
        encoded = canonical.encode("utf-8")
    except (RecursionError, TypeError, ValueError, UnicodeEncodeError) as error:
        raise IngestionValidationError(f"{path} cannot be represented as canonical JSON") from error
    if len(encoded) > MAX_JSON_DOCUMENT_BYTES:
        raise IngestionPayloadTooLargeError(
            f"{path} canonical JSON contains {len(encoded)} bytes; limit is "
            f"{MAX_JSON_DOCUMENT_BYTES}"
        )
    decoded: object = json.loads(canonical)
    if not isinstance(decoded, dict):
        raise IngestionValidationError(f"{path} must be a JSON object")
    return cast(dict[str, Any], decoded)


def _compact_json(value: object) -> str:
    return json.dumps(
        value, allow_nan=False, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )


def _decode_object(value: str) -> dict[str, Any]:
    document: object = json.loads(value)
    if not isinstance(document, dict):
        raise RuntimeError("stored canonical JSON is not an object")
    return cast(dict[str, Any], document)


def _require_keys(
    value: Mapping[str, object],
    required: set[str],
    optional: set[str],
    path: str,
) -> None:
    actual = set(value)
    missing = sorted(required - actual)
    unknown = sorted(actual - required - optional)
    if missing or unknown:
        raise IngestionValidationError(
            f"{path} keys do not match v1; missing={missing!r}, unknown={unknown!r}"
        )


def _require_object(value: object, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise IngestionValidationError(f"{path} must be a JSON object")
    return cast(dict[str, Any], value)


def _require_list(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise IngestionValidationError(f"{path} must be a JSON array")
    return cast(list[object], value)


def _require_string(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise IngestionValidationError(f"{path} must be a string")
    return value


def _require_bounded_string(value: object, maximum: int, path: str) -> str:
    text = _require_string(value, path)
    if not 1 <= len(text) <= maximum:
        raise IngestionValidationError(f"{path} must contain 1 to {maximum} characters")
    return text


def _optional_bounded_string(
    value: Mapping[str, object], key: str, maximum: int, path: str
) -> str | None:
    if key not in value:
        return None
    return _require_bounded_string(value[key], maximum, path)


def _require_bounded_size(value: object, path: str, maximum: int) -> int:
    if type(value) is not int:
        raise IngestionValidationError(f"{path} must be an integer")
    size = value
    if not 0 <= size <= maximum:
        raise IngestionPayloadTooLargeError(f"{path} must be between 0 and {maximum}")
    return size


def _require_pattern(value: object, pattern: re.Pattern[str], path: str) -> str:
    text = _require_string(value, path)
    if pattern.fullmatch(text) is None:
        raise IngestionValidationError(f"{path} does not match the public v1 pattern")
    return text


def _require_type_name(value: object, path: str) -> str:
    text = _require_string(value, path)
    if not 1 <= len(text) <= 128 or _TYPE_NAME_PATTERN.fullmatch(text) is None:
        raise IngestionValidationError(f"{path} must be a valid v1 type name")
    return text


def _require_timestamp(value: object, path: str) -> tuple[str, datetime]:
    text = _require_string(value, path)
    if _RFC3339_PATTERN.fullmatch(text) is None:
        raise IngestionValidationError(f"{path} must be an RFC 3339 date-time with an offset")
    normalized = f"{text[:-1]}+00:00" if text[-1] in {"Z", "z"} else text
    leap_second = normalized[17:19] == "60"
    if leap_second:
        normalized = f"{normalized[:17]}59{normalized[19:]}"
    try:
        instant = datetime.fromisoformat(normalized)
        if leap_second:
            instant += timedelta(seconds=1)
    except (OverflowError, ValueError) as error:
        raise IngestionValidationError(f"{path} must be a valid RFC 3339 date-time") from error
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise IngestionValidationError(f"{path} must include a time-zone offset")
    return text, instant


def _require_unique(values: tuple[str, ...], path: str) -> None:
    if len(values) != len(set(values)):
        raise IngestionValidationError(f"{path} must contain unique values")
