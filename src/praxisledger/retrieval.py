"""Typed, bounded retrieval contracts and deterministic lexical preparation."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, cast

MAX_EXACT_SELECTORS: Final = 32
MAX_LEXICAL_ATOMS: Final = 32
MAX_LEXICAL_TERMS: Final = 32
MAX_LEXICAL_PHRASES: Final = 16
MAX_ATOM_CHARACTERS: Final = 256
MAX_COMPILED_QUERY_BYTES: Final = 4_096
MAX_RETRIEVAL_RESULTS: Final = 100
MAX_INDEX_ENTRIES: Final = 10_000
MAX_INDEX_TEXT_BYTES: Final = 16 * 1024 * 1024
MAX_LEDGER_RECORDS: Final = 10_000
MAX_LEDGER_BYTES: Final = 16 * 1024 * 1024
INDEX_CHUNK_CHARACTERS: Final = 2_048
MAX_FTS_PROGRESS_CALLBACKS: Final = 1_000
FTS_PROGRESS_INTERVAL: Final = 1_000

_REQUEST_ID = re.compile(r"^ret_[a-z0-9][a-z0-9._-]{0,127}$")
_ARTIFACT_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_EVENT_ID = re.compile(r"^evt_[a-z0-9][a-z0-9._-]{0,127}$")
_OBSERVATION_ID = re.compile(r"^obs_[a-z0-9][a-z0-9._-]{0,127}$")
_ENTITY_ID = re.compile(r"^ent_[a-z0-9][a-z0-9._-]{0,127}$")
_EDGE_ID = re.compile(r"^edge_[a-z0-9][a-z0-9._-]{0,127}$")
_CLAIM_ID = re.compile(r"^claim_[a-z0-9][a-z0-9._-]{0,127}$")
_TYPE_NAME = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_MEDIA_TYPE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:\s*;[^\r\n]*)?$")
_TEXT_MEDIA_TYPES: Final = frozenset(
    {
        "application/json",
        "application/ld+json",
        "application/xml",
        "text/csv",
        "text/html",
        "text/markdown",
        "text/plain",
        "text/xml",
    }
)

type ExactKind = Literal["artifact", "event", "observation", "entity", "edge", "claim"]
type SourceKind = ExactKind
type MatchOperator = Literal["all", "any"]
type RetrievalStage = Literal["exact", "lexical"]


class RetrievalError(RuntimeError):
    """Stable base class for SDK and CLI retrieval failures."""

    code: str = "storage_failure"
    exit_code: int = 5


class RetrievalValidationError(RetrievalError, ValueError):
    """Raised when a retrieval request violates the public bounded grammar."""

    code = "invalid_request"
    exit_code = 3


class RetrievalResourceLimitError(RetrievalValidationError):
    """Raised before caller-controlled work can exceed a declared resource bound."""

    code = "resource_limit"


class RetrievalRevisionMismatchError(RetrievalError):
    """Raised when a caller names a revision other than the current ledger state."""

    code = "revision_mismatch"
    exit_code = 4


class StaleIndexError(RetrievalError):
    """Raised when lexical state is absent or does not cover the current ledger revision."""

    code = "stale_index"
    exit_code = 4


class RetrievalStorageError(RetrievalError):
    """Raised when canonical or derived retrieval state cannot be read safely."""


@dataclass(frozen=True, slots=True)
class ExactSelector:
    """One exact stable-identity lookup."""

    kind: ExactKind
    source_id: str
    event_id: str | None = None

    @property
    def source_ref(self) -> str:
        if self.kind == "observation":
            return f"observation:{self.event_id}:{self.source_id}"
        return f"{self.kind}:{self.source_id}"


@dataclass(frozen=True, slots=True)
class LexicalClause:
    """Literal-only lexical grammar compiled internally to FTS5."""

    match: MatchOperator
    terms: tuple[str, ...]
    phrases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RetrievalFilters:
    """Closed typed filters applied before a hit is returned."""

    event_types: tuple[str, ...] = ()
    observation_kinds: tuple[str, ...] = ()
    media_types: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.event_types or self.observation_kinds or self.media_types)


@dataclass(frozen=True, slots=True)
class RetrievalRequest:
    """Validated retrieval input independent of JSON parsing or SQLite syntax."""

    request_id: str
    exact: tuple[ExactSelector, ...]
    lexical: LexicalClause | None
    filters: RetrievalFilters
    limit: int
    ledger_revision: str | None = None


@dataclass(frozen=True, slots=True)
class SourceMetadata:
    """Filterable source fields stored beside, but not inside, the term index."""

    media_type: str | None = None
    event_type: str | None = None
    observation_kind: str | None = None

    def as_dict(self) -> dict[str, str]:
        value: dict[str, str] = {}
        if self.media_type is not None:
            value["media_type"] = self.media_type
        if self.event_type is not None:
            value["event_type"] = self.event_type
        if self.observation_kind is not None:
            value["observation_kind"] = self.observation_kind
        return value


@dataclass(frozen=True, slots=True)
class ExactRecord:
    """One exact record reconstructed from stored canonical or projected state."""

    source_ref: str
    source_kind: SourceKind
    source_id: str
    event_id: str | None
    content: str
    citations: tuple[str, ...]
    metadata: SourceMetadata


@dataclass(frozen=True, slots=True)
class LexicalSource:
    """Stable mapping row for one contentless FTS entry."""

    source_ref: str
    source_kind: Literal["artifact", "observation"]
    source_id: str
    event_id: str | None
    chunk_ordinal: int
    content_digest: str
    metadata: SourceMetadata

    @property
    def base_source_ref(self) -> str:
        if self.source_kind == "observation":
            return f"observation:{self.event_id}:{self.source_id}"
        return f"artifact:{self.source_id}"


@dataclass(frozen=True, slots=True)
class LexicalIndexEntry:
    """Ephemeral rebuild input; content is inserted into FTS but not the mapping table."""

    source: LexicalSource
    content: str


@dataclass(frozen=True, slots=True)
class LexicalMatch:
    """One ranked mapping returned by SQLite FTS5."""

    source: LexicalSource
    fts5_bm25: float


@dataclass(frozen=True, slots=True)
class RetrievalHit:
    """Deterministically ranked evidence or record hit."""

    rank: int
    source_ref: str
    source_kind: SourceKind
    source_id: str
    event_id: str | None
    chunk_ordinal: int | None
    content: str
    citations: tuple[str, ...]
    stages: tuple[RetrievalStage, ...]
    signals: tuple[tuple[str, float], ...]
    metadata: SourceMetadata

    def with_rank(self, rank: int) -> RetrievalHit:
        """Return the same immutable hit with its final one-based rank."""

        return replace(self, rank=rank)

    def as_dict(self) -> dict[str, Any]:
        """Return the public retrieval-result representation."""

        source: dict[str, str] = {"kind": self.source_kind, "id": self.source_id}
        if self.event_id is not None:
            source["event_id"] = self.event_id
        return {
            "rank": self.rank,
            "source_ref": self.source_ref,
            "source": source,
            "chunk_ordinal": self.chunk_ordinal,
            "content": self.content,
            "citations": list(self.citations),
            "stages": list(self.stages),
            "signals": dict(self.signals),
            "source_metadata": self.metadata.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """Successful versioned retrieval result."""

    request_id: str
    ledger_revision: str
    hits: tuple[RetrievalHit, ...]

    @property
    def result_fingerprint(self) -> str:
        return _fingerprint(self._document(include_fingerprint=False))

    def _document(self, *, include_fingerprint: bool) -> dict[str, Any]:
        document: dict[str, Any] = {
            "schema_version": "praxisledger.retrieval_result/v1",
            "ok": True,
            "request_id": self.request_id,
            "ledger_revision": self.ledger_revision,
            "hits": [hit.as_dict() for hit in self.hits],
        }
        if include_fingerprint:
            document["result_fingerprint"] = self.result_fingerprint
        return document

    def as_dict(self) -> dict[str, Any]:
        """Return canonical JSON-facing data including its self-excluding fingerprint."""

        return self._document(include_fingerprint=True)


@dataclass(frozen=True, slots=True)
class IndexState:
    """Persisted source revision and deterministic derived-index identity."""

    ledger_revision: str
    entry_count: int
    index_fingerprint: str


@dataclass(frozen=True, slots=True)
class IndexReceipt:
    """Successful versioned lexical-index rebuild result."""

    ledger_revision: str
    entry_count: int
    index_fingerprint: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "praxisledger.index_result/v1",
            "ok": True,
            "operation": "rebuild",
            "ledger_revision": self.ledger_revision,
            "entry_count": self.entry_count,
            "index_fingerprint": self.index_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class EvidenceSnapshot:
    """Bounded canonical records captured at one current-state revision."""

    ledger_revision: str
    artifacts: tuple[Any, ...]
    events: tuple[Any, ...]


def canonical_json(value: object) -> str:
    """Serialize public fingerprints and exact records deterministically."""

    return json.dumps(
        value, allow_nan=False, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )


def normalize_text(value: str) -> str:
    """Normalize line endings and Unicode without collapsing evidence content."""

    return unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))


def chunk_text(value: str) -> tuple[tuple[int, str], ...]:
    """Split normalized text into deterministic fixed-size character windows."""

    normalized = normalize_text(value)
    chunks: list[tuple[int, str]] = []
    for start in range(0, len(normalized), INDEX_CHUNK_CHARACTERS):
        content = normalized[start : start + INDEX_CHUNK_CHARACTERS]
        if content.strip():
            chunks.append((start // INDEX_CHUNK_CHARACTERS, content))
    return tuple(chunks)


def is_text_media_type(media_type: str) -> bool:
    """Return whether an explicitly allowlisted media type is lexical text."""

    normalized = media_type.split(";", 1)[0].strip().lower()
    return normalized in _TEXT_MEDIA_TYPES


def content_digest(content: str) -> str:
    return f"sha256:{hashlib.sha256(content.encode('utf-8')).hexdigest()}"


def build_index_fingerprint(ledger_revision: str, entries: Sequence[LexicalIndexEntry]) -> str:
    """Fingerprint the ordered source mapping, not SQLite's implementation details."""

    return _fingerprint(
        {
            "schema_version": "praxisledger.lexical-index/v1",
            "ledger_revision": ledger_revision,
            "entries": [
                {
                    "source_ref": entry.source.source_ref,
                    "content_digest": entry.source.content_digest,
                    "source_metadata": entry.source.metadata.as_dict(),
                }
                for entry in entries
            ],
        }
    )


def parse_retrieval_request(document: Mapping[str, object]) -> RetrievalRequest:
    """Validate a JSON-shaped request into the closed retrieval grammar."""

    root = _object(document, "request")
    _keys(
        root,
        required={"schema_version", "request_id", "limit"},
        optional={"ledger_revision", "exact", "lexical", "filters"},
        path="request",
    )
    if root["schema_version"] != "praxisledger.retrieval_request/v1":
        raise RetrievalValidationError(
            "request.schema_version must be 'praxisledger.retrieval_request/v1'"
        )
    request_id = _pattern(root["request_id"], _REQUEST_ID, "request.request_id")
    ledger_revision_value = root.get("ledger_revision")
    ledger_revision = (
        None
        if ledger_revision_value is None
        else _pattern(ledger_revision_value, _ARTIFACT_ID, "request.ledger_revision")
    )
    limit = _integer(root["limit"], 1, MAX_RETRIEVAL_RESULTS, "request.limit")

    exact_values = _array(root.get("exact", []), "request.exact")
    if len(exact_values) > MAX_EXACT_SELECTORS:
        raise RetrievalResourceLimitError(
            f"request.exact has more than {MAX_EXACT_SELECTORS} selectors"
        )
    exact = tuple(_parse_exact(item, index) for index, item in enumerate(exact_values))
    identities = tuple((item.kind, item.event_id, item.source_id) for item in exact)
    if len(set(identities)) != len(identities):
        raise RetrievalValidationError("request.exact selectors must be unique")

    lexical_value = root.get("lexical")
    lexical = None if lexical_value is None else _parse_lexical(lexical_value)
    if not exact and lexical is None:
        raise RetrievalValidationError(
            "request requires exact selectors, a lexical clause, or both"
        )

    filters_value = root.get("filters", {})
    filters = _parse_filters(filters_value)
    return RetrievalRequest(
        request_id=request_id,
        exact=tuple(sorted(exact, key=lambda item: item.source_ref)),
        lexical=lexical,
        filters=filters,
        limit=limit,
        ledger_revision=ledger_revision,
    )


def compile_lexical_query(clause: LexicalClause) -> str:
    """Compile validated literals to a bounded FTS5 expression with no raw syntax."""

    atoms = clause.terms + clause.phrases
    if not atoms:
        raise RetrievalValidationError("lexical clause must contain at least one atom")
    operator = " AND " if clause.match == "all" else " OR "
    compiled = operator.join(f'"{atom.replace(chr(34), chr(34) * 2)}"' for atom in atoms)
    if len(compiled.encode("utf-8")) > MAX_COMPILED_QUERY_BYTES:
        raise RetrievalResourceLimitError(
            f"compiled lexical query exceeds {MAX_COMPILED_QUERY_BYTES} UTF-8 bytes"
        )
    return compiled


def retrieval_failure_document(
    error: RetrievalError, *, request_id: str | None = None
) -> dict[str, Any]:
    """Return the failure branch of retrieval_result/v1."""

    document: dict[str, Any] = {
        "schema_version": "praxisledger.retrieval_result/v1",
        "ok": False,
        "error": {"code": error.code, "message": bounded_error_message(error)},
    }
    if request_id is not None and _REQUEST_ID.fullmatch(request_id):
        document["request_id"] = request_id
    return document


def index_failure_document(error: RetrievalError) -> dict[str, Any]:
    """Return the failure branch of index_result/v1."""

    return {
        "schema_version": "praxisledger.index_result/v1",
        "ok": False,
        "operation": "rebuild",
        "error": {"code": error.code, "message": bounded_error_message(error)},
    }


def bounded_error_message(error: BaseException) -> str:
    """Keep public failure envelopes inside their contract without losing the error class."""

    message = str(error) or error.__class__.__name__
    return message if len(message) <= 4_096 else f"{message[:4_093]}..."


def exact_hit(record: ExactRecord) -> RetrievalHit:
    return RetrievalHit(
        rank=0,
        source_ref=record.source_ref,
        source_kind=record.source_kind,
        source_id=record.source_id,
        event_id=record.event_id,
        chunk_ordinal=None,
        content=record.content,
        citations=record.citations,
        stages=("exact",),
        signals=(("exact_match", 1.0),),
        metadata=record.metadata,
    )


def lexical_hit(match: LexicalMatch, content: str) -> RetrievalHit:
    source = match.source
    return RetrievalHit(
        rank=0,
        source_ref=source.source_ref,
        source_kind=source.source_kind,
        source_id=source.source_id,
        event_id=source.event_id,
        chunk_ordinal=source.chunk_ordinal,
        content=content,
        citations=(source.base_source_ref,),
        stages=("lexical",),
        signals=(("fts5_bm25", match.fts5_bm25),),
        metadata=source.metadata,
    )


def _parse_exact(value: object, index: int) -> ExactSelector:
    path = f"request.exact[{index}]"
    item = _object(value, path)
    _keys(item, required={"kind", "id"}, optional={"event_id"}, path=path)
    kind_value = item["kind"]
    if kind_value not in {"artifact", "event", "observation", "entity", "edge", "claim"}:
        raise RetrievalValidationError(f"{path}.kind is not supported")
    kind = cast(ExactKind, kind_value)
    patterns = {
        "artifact": _ARTIFACT_ID,
        "event": _EVENT_ID,
        "observation": _OBSERVATION_ID,
        "entity": _ENTITY_ID,
        "edge": _EDGE_ID,
        "claim": _CLAIM_ID,
    }
    source_id = _pattern(item["id"], patterns[kind], f"{path}.id")
    event_value = item.get("event_id")
    if kind == "observation":
        if event_value is None:
            raise RetrievalValidationError(f"{path}.event_id is required for an observation")
        event_id = _pattern(event_value, _EVENT_ID, f"{path}.event_id")
    else:
        if event_value is not None:
            raise RetrievalValidationError(f"{path}.event_id is allowed only for an observation")
        event_id = None
    return ExactSelector(kind=kind, source_id=source_id, event_id=event_id)


def _parse_lexical(value: object) -> LexicalClause:
    item = _object(value, "request.lexical")
    _keys(
        item,
        required={"match"},
        optional={"terms", "phrases"},
        path="request.lexical",
    )
    match_value = item["match"]
    if match_value not in {"all", "any"}:
        raise RetrievalValidationError("request.lexical.match must be 'all' or 'any'")
    terms = _literal_array(item.get("terms", []), MAX_LEXICAL_TERMS, "request.lexical.terms")
    phrases = _literal_array(
        item.get("phrases", []), MAX_LEXICAL_PHRASES, "request.lexical.phrases", phrase=True
    )
    if not terms and not phrases:
        raise RetrievalValidationError("request.lexical requires at least one term or phrase")
    if len(terms) + len(phrases) > MAX_LEXICAL_ATOMS:
        raise RetrievalResourceLimitError(
            f"request.lexical has more than {MAX_LEXICAL_ATOMS} total atoms"
        )
    return LexicalClause(match=cast(MatchOperator, match_value), terms=terms, phrases=phrases)


def _literal_array(
    value: object, maximum: int, path: str, *, phrase: bool = False
) -> tuple[str, ...]:
    values = _array(value, path)
    if len(values) > maximum:
        raise RetrievalResourceLimitError(f"{path} has more than {maximum} values")
    normalized: list[str] = []
    for index, raw in enumerate(values):
        atom_path = f"{path}[{index}]"
        if not isinstance(raw, str):
            raise RetrievalValidationError(f"{atom_path} must be a string")
        atom = normalize_text(raw)
        if not atom or len(atom) > MAX_ATOM_CHARACTERS:
            raise RetrievalValidationError(
                f"{atom_path} must contain 1 to {MAX_ATOM_CHARACTERS} characters"
            )
        if any(ord(character) < 32 and character not in {" ", "\t"} for character in atom):
            raise RetrievalValidationError(f"{atom_path} contains a control character")
        if not phrase and any(character.isspace() for character in atom):
            raise RetrievalValidationError(f"{atom_path} must be one literal term")
        if not any(character.isalnum() for character in atom):
            raise RetrievalValidationError(f"{atom_path} must contain a letter or number")
        normalized.append(atom)
    if len(set(normalized)) != len(normalized):
        raise RetrievalValidationError(f"{path} values must be unique after normalization")
    return tuple(normalized)


def _parse_filters(value: object) -> RetrievalFilters:
    item = _object(value, "request.filters")
    _keys(
        item,
        required=set(),
        optional={"event_types", "observation_kinds", "media_types"},
        path="request.filters",
    )
    event_types = _filter_values(item.get("event_types", []), _TYPE_NAME, "event_types")
    observation_kinds = _filter_values(
        item.get("observation_kinds", []), _TYPE_NAME, "observation_kinds"
    )
    media_types = _filter_values(item.get("media_types", []), _MEDIA_TYPE, "media_types")
    return RetrievalFilters(
        event_types=event_types,
        observation_kinds=observation_kinds,
        media_types=media_types,
    )


def _filter_values(value: object, pattern: re.Pattern[str], name: str) -> tuple[str, ...]:
    path = f"request.filters.{name}"
    values = _array(value, path)
    if len(values) > 16:
        raise RetrievalResourceLimitError(f"{path} has more than 16 values")
    parsed = tuple(_pattern(item, pattern, f"{path}[{index}]") for index, item in enumerate(values))
    if len(set(parsed)) != len(parsed):
        raise RetrievalValidationError(f"{path} values must be unique")
    return tuple(sorted(parsed))


def _object(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise RetrievalValidationError(f"{path} must be an object with string keys")
    return dict(cast(Mapping[str, object], value))


def _array(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        raise RetrievalValidationError(f"{path} must be an array")
    return cast(list[object], value)


def _keys(
    value: Mapping[str, object], *, required: set[str], optional: set[str], path: str
) -> None:
    missing = sorted(required - value.keys())
    unknown = sorted(value.keys() - required - optional)
    if missing:
        raise RetrievalValidationError(f"{path} is missing required fields: {missing!r}")
    if unknown:
        raise RetrievalValidationError(f"{path} has unknown fields: {unknown!r}")


def _pattern(value: object, pattern: re.Pattern[str], path: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise RetrievalValidationError(f"{path} has an invalid value")
    return value


def _integer(value: object, minimum: int, maximum: int, path: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise RetrievalValidationError(f"{path} must be an integer from {minimum} to {maximum}")
    return value


def _fingerprint(value: object) -> str:
    payload = canonical_json(value).encode("utf-8")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"
