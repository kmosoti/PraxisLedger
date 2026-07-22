"""Hardened SQLite adapter and ordered storage migrations."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Final, Literal, Self, cast

from praxisledger.graph_projection import (
    MAX_GRAPH_SNAPSHOT_BYTES,
    MAX_PROJECTED_CLAIMS,
    MAX_PROJECTED_CONFLICTS,
    MAX_PROJECTED_EDGES,
    MAX_PROJECTED_ENTITIES,
    MAX_PROJECTED_RECORDS,
    GraphError,
    GraphProjectionReceipt,
    GraphProjectionState,
    GraphResourceLimitError,
    GraphRevisionMismatchError,
    GraphSnapshot,
    GraphStorageError,
    StaleGraphError,
    restore_graph_snapshot,
)
from praxisledger.ingestion import (
    MAX_ARTIFACT_REFERENCES,
    MAX_ENTITY_REFERENCES_PER_OBSERVATION,
    MAX_JSON_DOCUMENT_BYTES,
    MAX_OBSERVATIONS,
    MAX_TOTAL_REFERENCES,
    ArtifactRecord,
    EvidenceEventRecord,
    IngestionConflictError,
    IngestionError,
    IngestionStorageError,
    MissingReferenceError,
    parse_json_document,
    validate_artifact_document,
    validate_event_document,
)
from praxisledger.ledger import LedgerSettings
from praxisledger.reasoning import (
    MAX_REASON_RESULT_BYTES,
    ReasoningError,
    ReasoningExecutionConflictError,
    ReasoningRevisionMismatchError,
    ReasoningStorageError,
    ReasonResult,
    parse_reason_result_bytes,
    replay_reason_result,
)
from praxisledger.reasoning import (
    canonical_json as reasoning_canonical_json,
)
from praxisledger.retrieval import (
    FTS_PROGRESS_INTERVAL,
    MAX_FTS_PROGRESS_CALLBACKS,
    MAX_INDEX_ENTRIES,
    MAX_INDEX_TEXT_BYTES,
    MAX_LEDGER_BYTES,
    MAX_LEDGER_RECORDS,
    EvidenceSnapshot,
    ExactRecord,
    ExactSelector,
    IndexReceipt,
    IndexState,
    LexicalIndexEntry,
    LexicalMatch,
    LexicalSource,
    RetrievalError,
    RetrievalFilters,
    RetrievalRequest,
    RetrievalResourceLimitError,
    RetrievalRevisionMismatchError,
    RetrievalStorageError,
    SourceMetadata,
    StaleIndexError,
    build_index_fingerprint,
    canonical_json,
    content_digest,
)

CURRENT_SCHEMA_VERSION: Final = 6
DEFAULT_BUSY_TIMEOUT_MS: Final = 5_000
MAX_BUSY_TIMEOUT_MS: Final = 60_000
MAX_SQLITE_VALUE_BYTES: Final = 32 * 1024 * 1024
MAX_SQLITE_SQL_BYTES: Final = 1024 * 1024
MAX_INDEX_MAPPING_BYTES: Final = 16 * 1024 * 1024
MAX_FTS_STATE_RECORDS: Final = 100_000
MAX_FTS_STATE_BYTES: Final = 64 * 1024 * 1024
MAX_MIGRATION_HISTORY_ENTRIES: Final = 256
MAX_MIGRATION_HISTORY_BYTES: Final = 64 * 1024
MAX_SCHEMA_OBJECTS: Final = 256
MAX_SCHEMA_TEXT_BYTES: Final = 4 * 1024 * 1024
INTEGRITY_PROGRESS_INTERVAL: Final = 1_000
MAX_INTEGRITY_PROGRESS_CALLBACKS: Final = 100_000
MAX_INTEGRITY_DIAGNOSTICS: Final = 100
MAX_INTEGRITY_DIAGNOSTIC_BYTES: Final = 64 * 1024
MAX_PREFLIGHT_SNAPSHOT_BYTES: Final = 1024 * 1024 * 1024
PREFLIGHT_COPY_CHUNK_BYTES: Final = 1024 * 1024
PREFLIGHT_SCHEMA_PROGRESS_INTERVAL: Final = 1_000
MAX_PREFLIGHT_SCHEMA_PROGRESS_CALLBACKS: Final = 100_000
_SQLITE_ASCII_LOWER_TRANSLATION: Final = str.maketrans(
    {chr(code): chr(code + 32) for code in range(ord("A"), ord("Z") + 1)}
)
_SQLITE_WHITESPACE: Final = frozenset(" \t\n\f\r")
_DATABASE_INITIALIZATION_CONDITION: Final = threading.Condition()
_INITIALIZING_DATABASES: Final[set[Path]] = set()


class MigrationError(RuntimeError):
    """Raised when the storage migration chain cannot advance safely."""


class UnsafeDatabasePathError(ValueError):
    """Raised when a database path would traverse a symbolic link."""


class IntegrityCheckError(RuntimeError):
    """Raised when SQLite cannot complete an integrity check safely."""


class IntegrityCheckLimitError(IntegrityCheckError):
    """Raised when SQLite integrity work exceeds its configured resource budget."""


@dataclass(frozen=True, slots=True)
class Migration:
    """One ordered, atomic storage migration."""

    version: int
    name: str
    statements: tuple[str, ...]


_MIGRATION_TABLE_SQL: Final = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    applied_at TEXT NOT NULL
) STRICT
"""

_MIGRATIONS: Final[tuple[Migration, ...]] = (
    Migration(
        version=1,
        name="canonical_evidence",
        statements=(
            """
            CREATE TABLE artifacts (
                digest TEXT PRIMARY KEY
                    CHECK (
                        length(digest) = 71
                        AND substr(digest, 1, 7) = 'sha256:'
                        AND substr(digest, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                media_type TEXT NOT NULL,
                original_byte_size INTEGER NOT NULL CHECK (original_byte_size >= 0),
                stored_byte_size INTEGER NOT NULL CHECK (stored_byte_size >= 0),
                storage_encoding TEXT NOT NULL CHECK (storage_encoding IN ('identity', 'zstd')),
                created_at TEXT NOT NULL,
                provenance_json TEXT NOT NULL CHECK (json_valid(provenance_json)),
                metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json))
            ) STRICT
            """,
            """
            CREATE TABLE evidence_events (
                event_id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                source_json TEXT NOT NULL CHECK (json_valid(source_json)),
                metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json))
            ) STRICT
            """,
            """
            CREATE TABLE observations (
                event_id TEXT NOT NULL REFERENCES evidence_events(event_id) ON DELETE RESTRICT,
                observation_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                body TEXT NOT NULL CHECK (length(body) > 0),
                attributes_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes_json)),
                PRIMARY KEY (event_id, observation_id)
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE entities (
                entity_id TEXT PRIMARY KEY,
                entity_type TEXT NOT NULL,
                name TEXT NOT NULL CHECK (length(name) > 0),
                first_observed_at TEXT NOT NULL,
                attributes_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes_json))
            ) STRICT
            """,
            """
            CREATE TABLE event_artifacts (
                event_id TEXT NOT NULL REFERENCES evidence_events(event_id) ON DELETE RESTRICT,
                digest TEXT NOT NULL REFERENCES artifacts(digest) ON DELETE RESTRICT,
                ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                PRIMARY KEY (event_id, digest),
                UNIQUE (event_id, ordinal)
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE observation_entities (
                event_id TEXT NOT NULL,
                observation_id TEXT NOT NULL,
                entity_id TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE RESTRICT,
                ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                PRIMARY KEY (event_id, observation_id, entity_id),
                UNIQUE (event_id, observation_id, ordinal),
                FOREIGN KEY (event_id, observation_id)
                    REFERENCES observations(event_id, observation_id) ON DELETE RESTRICT
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE entity_aliases (
                entity_id TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE CASCADE,
                alias TEXT NOT NULL CHECK (length(alias) > 0),
                ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                PRIMARY KEY (entity_id, alias),
                UNIQUE (entity_id, ordinal)
            ) STRICT, WITHOUT ROWID
            """,
        ),
    ),
    Migration(
        version=2,
        name="derived_projections",
        statements=(
            """
            CREATE TABLE chunks (
                chunk_id TEXT PRIMARY KEY,
                artifact_digest TEXT NOT NULL REFERENCES artifacts(digest) ON DELETE RESTRICT,
                ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                text TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
                UNIQUE (artifact_digest, ordinal)
            ) STRICT
            """,
            """
            CREATE TABLE graph_edges (
                edge_id TEXT PRIMARY KEY,
                source_entity_id TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE RESTRICT,
                target_entity_id TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE RESTRICT,
                relation_type TEXT NOT NULL,
                valid_from TEXT NOT NULL,
                valid_until TEXT,
                confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
                status TEXT NOT NULL CHECK (status IN ('active', 'retracted', 'superseded')),
                CHECK (valid_until IS NULL OR valid_until > valid_from)
            ) STRICT
            """,
            """
            CREATE TABLE edge_supersessions (
                edge_id TEXT NOT NULL REFERENCES graph_edges(edge_id) ON DELETE RESTRICT,
                superseded_edge_id TEXT NOT NULL REFERENCES graph_edges(edge_id) ON DELETE RESTRICT,
                PRIMARY KEY (edge_id, superseded_edge_id),
                CHECK (edge_id <> superseded_edge_id)
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE claims (
                claim_id TEXT PRIMARY KEY,
                subject_entity_id TEXT NOT NULL REFERENCES entities(entity_id) ON DELETE RESTRICT,
                predicate TEXT NOT NULL,
                object_kind TEXT NOT NULL CHECK (object_kind IN ('entity', 'value')),
                object_entity_id TEXT REFERENCES entities(entity_id) ON DELETE RESTRICT,
                object_json TEXT,
                valid_from TEXT NOT NULL,
                valid_until TEXT,
                confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
                status TEXT NOT NULL
                    CHECK (status IN ('accepted', 'candidate', 'retracted', 'superseded')),
                derived_at TEXT NOT NULL,
                CHECK (valid_until IS NULL OR valid_until > valid_from),
                CHECK (
                    (object_kind = 'entity'
                        AND object_entity_id IS NOT NULL
                        AND object_json IS NULL)
                    OR
                    (object_kind = 'value'
                        AND object_entity_id IS NULL
                        AND object_json IS NOT NULL
                        AND json_valid(object_json))
                )
            ) STRICT
            """,
            """
            CREATE TABLE claim_supersessions (
                claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE RESTRICT,
                superseded_claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE RESTRICT,
                PRIMARY KEY (claim_id, superseded_claim_id),
                CHECK (claim_id <> superseded_claim_id)
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE evidence_links (
                subject_kind TEXT NOT NULL
                    CHECK (subject_kind IN ('entity', 'edge', 'claim', 'projection')),
                subject_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                observation_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                PRIMARY KEY (subject_kind, subject_id, event_id, observation_id),
                UNIQUE (subject_kind, subject_id, ordinal),
                FOREIGN KEY (event_id, observation_id)
                    REFERENCES observations(event_id, observation_id) ON DELETE RESTRICT
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE projection_metadata (
                projection_kind TEXT NOT NULL,
                projection_id TEXT NOT NULL,
                ledger_revision TEXT NOT NULL,
                generated_at TEXT NOT NULL,
                content_digest TEXT NOT NULL,
                policy_version TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
                PRIMARY KEY (projection_kind, projection_id)
            ) STRICT, WITHOUT ROWID
            """,
        ),
    ),
    Migration(
        version=3,
        name="observation_order",
        statements=(
            """
            ALTER TABLE observations
            ADD COLUMN ordinal INTEGER NOT NULL DEFAULT 0 CHECK (ordinal >= 0)
            """,
            """
            WITH ranked(event_id, observation_id, ordinal) AS MATERIALIZED (
                SELECT event_id,
                       observation_id,
                       row_number() OVER (
                           PARTITION BY event_id ORDER BY observation_id
                       ) - 1
                FROM observations
            )
            UPDATE observations AS current
            SET ordinal = ranked.ordinal
            FROM ranked
            WHERE ranked.event_id = current.event_id
              AND ranked.observation_id = current.observation_id
            """,
            """
            CREATE UNIQUE INDEX observations_event_ordinal
            ON observations(event_id, ordinal)
            """,
        ),
    ),
    Migration(
        version=4,
        name="lexical_retrieval",
        statements=(
            """
            CREATE TABLE lexical_sources (
                row_id INTEGER PRIMARY KEY CHECK (row_id > 0),
                source_ref TEXT NOT NULL UNIQUE,
                source_kind TEXT NOT NULL CHECK (source_kind IN ('artifact', 'observation')),
                source_id TEXT NOT NULL,
                event_id TEXT,
                chunk_ordinal INTEGER NOT NULL CHECK (chunk_ordinal >= 0),
                content_digest TEXT NOT NULL
                    CHECK (
                        length(content_digest) = 71
                        AND substr(content_digest, 1, 7) = 'sha256:'
                        AND substr(content_digest, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                media_type TEXT,
                event_type TEXT,
                observation_kind TEXT,
                CHECK (
                    (source_kind = 'artifact' AND event_id IS NULL AND media_type IS NOT NULL)
                    OR
                    (source_kind = 'observation' AND event_id IS NOT NULL
                        AND event_type IS NOT NULL AND observation_kind IS NOT NULL)
                )
            ) STRICT
            """,
            """
            CREATE VIRTUAL TABLE lexical_fts
            USING fts5(content, content='', tokenize='unicode61 remove_diacritics 0')
            """,
            """
            CREATE TABLE lexical_index_state (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                ledger_revision TEXT NOT NULL
                    CHECK (
                        length(ledger_revision) = 71
                        AND substr(ledger_revision, 1, 7) = 'sha256:'
                        AND substr(ledger_revision, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                entry_count INTEGER NOT NULL CHECK (entry_count >= 0),
                index_fingerprint TEXT NOT NULL
                    CHECK (
                        length(index_fingerprint) = 71
                        AND substr(index_fingerprint, 1, 7) = 'sha256:'
                        AND substr(index_fingerprint, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                fts_state_fingerprint TEXT NOT NULL
                    CHECK (
                        length(fts_state_fingerprint) = 71
                        AND substr(fts_state_fingerprint, 1, 7) = 'sha256:'
                        AND substr(fts_state_fingerprint, 8) NOT GLOB '*[^0-9a-f]*'
                    )
            ) STRICT, WITHOUT ROWID
            """,
        ),
    ),
    Migration(
        version=5,
        name="temporal_graph_projection",
        statements=(
            """
            CREATE TABLE graph_snapshots (
                graph_fingerprint TEXT PRIMARY KEY
                    CHECK (
                        length(graph_fingerprint) = 71
                        AND substr(graph_fingerprint, 1, 7) = 'sha256:'
                        AND substr(graph_fingerprint, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                ledger_revision TEXT NOT NULL
                    CHECK (
                        length(ledger_revision) = 71
                        AND substr(ledger_revision, 1, 7) = 'sha256:'
                        AND substr(ledger_revision, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                policy_id TEXT NOT NULL,
                policy_fingerprint TEXT NOT NULL
                    CHECK (
                        length(policy_fingerprint) = 71
                        AND substr(policy_fingerprint, 1, 7) = 'sha256:'
                        AND substr(policy_fingerprint, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                policy_json TEXT NOT NULL CHECK (json_valid(policy_json)),
                entity_count INTEGER NOT NULL CHECK (entity_count >= 0 AND entity_count <= 5000),
                edge_count INTEGER NOT NULL CHECK (edge_count >= 0 AND edge_count <= 5000),
                claim_count INTEGER NOT NULL CHECK (claim_count >= 0 AND claim_count <= 5000),
                conflict_count INTEGER NOT NULL
                    CHECK (conflict_count >= 0 AND conflict_count <= 5000),
                CHECK (entity_count + edge_count + claim_count + conflict_count <= 10000)
            ) STRICT
            """,
            """
            CREATE TABLE projected_entities (
                graph_fingerprint TEXT NOT NULL
                    REFERENCES graph_snapshots(graph_fingerprint) ON DELETE CASCADE,
                entity_id TEXT NOT NULL,
                record_json TEXT NOT NULL CHECK (json_valid(record_json)),
                PRIMARY KEY (graph_fingerprint, entity_id)
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE projected_edges (
                graph_fingerprint TEXT NOT NULL
                    REFERENCES graph_snapshots(graph_fingerprint) ON DELETE CASCADE,
                edge_id TEXT NOT NULL,
                source_entity_id TEXT NOT NULL,
                target_entity_id TEXT NOT NULL,
                relation_type TEXT NOT NULL,
                record_json TEXT NOT NULL CHECK (json_valid(record_json)),
                PRIMARY KEY (graph_fingerprint, edge_id)
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE projected_claims (
                graph_fingerprint TEXT NOT NULL
                    REFERENCES graph_snapshots(graph_fingerprint) ON DELETE CASCADE,
                claim_id TEXT NOT NULL,
                subject_entity_id TEXT NOT NULL,
                predicate TEXT NOT NULL,
                record_json TEXT NOT NULL CHECK (json_valid(record_json)),
                PRIMARY KEY (graph_fingerprint, claim_id)
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE projected_claim_conflicts (
                graph_fingerprint TEXT NOT NULL
                    REFERENCES graph_snapshots(graph_fingerprint) ON DELETE CASCADE,
                ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                left_claim_id TEXT NOT NULL,
                right_claim_id TEXT NOT NULL,
                record_json TEXT NOT NULL CHECK (json_valid(record_json)),
                PRIMARY KEY (graph_fingerprint, ordinal),
                CHECK (left_claim_id < right_claim_id)
            ) STRICT, WITHOUT ROWID
            """,
            """
            CREATE TABLE graph_projection_state (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                graph_fingerprint TEXT NOT NULL UNIQUE
                    REFERENCES graph_snapshots(graph_fingerprint) ON DELETE RESTRICT
            ) STRICT, WITHOUT ROWID
            """,
        ),
    ),
    Migration(
        version=6,
        name="reasoning_executions",
        statements=(
            """
            CREATE TABLE reasoning_executions (
                execution_id TEXT PRIMARY KEY
                    CHECK (
                        length(execution_id) = 37
                        AND substr(execution_id, 1, 5) = 'exec_'
                        AND substr(execution_id, 6) NOT GLOB '*[^0-9a-f]*'
                    ),
                query_id TEXT NOT NULL
                    CHECK (length(query_id) BETWEEN 5 AND 132
                        AND substr(query_id, 1, 4) = 'qry_'),
                ledger_revision TEXT NOT NULL
                    CHECK (
                        length(ledger_revision) = 71
                        AND substr(ledger_revision, 1, 7) = 'sha256:'
                        AND substr(ledger_revision, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                result_fingerprint TEXT NOT NULL UNIQUE
                    CHECK (
                        length(result_fingerprint) = 71
                        AND substr(result_fingerprint, 1, 7) = 'sha256:'
                        AND substr(result_fingerprint, 8) NOT GLOB '*[^0-9a-f]*'
                    ),
                result_json TEXT NOT NULL CHECK (json_valid(result_json))
            ) STRICT
            """,
            """
            CREATE INDEX reasoning_executions_query_revision
            ON reasoning_executions(query_id, ledger_revision, execution_id)
            """,
        ),
    ),
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_busy_timeout(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("busy_timeout_ms must be an integer")
    if not 0 <= value <= MAX_BUSY_TIMEOUT_MS:
        raise ValueError(f"busy_timeout_ms must be between 0 and {MAX_BUSY_TIMEOUT_MS}")
    return value


def _validate_database_path(path: Path) -> Path:
    candidate = Path(os.path.abspath(os.fspath(path.expanduser())))
    _reject_symlink_components(candidate)
    parent = candidate.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_symlink_components(candidate)
    return candidate


def _claim_fresh_database_initialization(database_path: Path) -> bool:
    """Coordinate first creation without weakening preflight for existing stores."""

    with _DATABASE_INITIALIZATION_CONDITION:
        while database_path in _INITIALIZING_DATABASES:
            _DATABASE_INITIALIZATION_CONDITION.wait()
        if database_path.exists():
            return False
        _INITIALIZING_DATABASES.add(database_path)
        return True


def _finish_fresh_database_initialization(database_path: Path) -> None:
    with _DATABASE_INITIALIZATION_CONDITION:
        _INITIALIZING_DATABASES.remove(database_path)
        _DATABASE_INITIALIZATION_CONDITION.notify_all()


def _reject_symlink_components(path: Path) -> None:
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise UnsafeDatabasePathError(f"database path must not traverse a symlink: {current}")


def _configure_connection_security(connection: sqlite3.Connection, busy_timeout_ms: int) -> None:
    """Apply connection-local controls before inspecting untrusted schema state."""

    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SQLITE_VALUE_BYTES)
    connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQLITE_SQL_BYTES)
    connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 100)
    connection.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 100)
    connection.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 50)
    connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 1_000)
    connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    connection.setlimit(sqlite3.SQLITE_LIMIT_WORKER_THREADS, 0)
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, False)
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    connection.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA trusted_schema = OFF")
    connection.execute("PRAGMA mmap_size = 0")


def _configure_connection(connection: sqlite3.Connection, busy_timeout_ms: int) -> None:
    _configure_connection_security(connection, busy_timeout_ms)
    journal_mode = str(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
    if journal_mode != "wal":
        raise MigrationError(f"SQLite refused WAL mode: {journal_mode}")


def _integrity_diagnostics(
    connection: sqlite3.Connection,
    *,
    quick: bool = False,
    include_foreign_keys: bool = True,
) -> tuple[str, ...]:
    """Run bounded SQLite integrity work and return deterministic diagnostics."""

    progress_calls = 0
    budget_exhausted = False
    handler_installed = False
    total_diagnostic_bytes = 0
    integrity: list[str] = []
    foreign_keys: list[str] = []

    def interrupt_expensive_check() -> int:
        nonlocal budget_exhausted, progress_calls
        progress_calls += 1
        budget_exhausted = progress_calls > MAX_INTEGRITY_PROGRESS_CALLBACKS
        return int(budget_exhausted)

    def append_diagnostic(target: list[str], value: object) -> None:
        nonlocal total_diagnostic_bytes
        if len(integrity) + len(foreign_keys) >= MAX_INTEGRITY_DIAGNOSTICS:
            raise IntegrityCheckLimitError(
                f"SQLite integrity diagnostics exceed {MAX_INTEGRITY_DIAGNOSTICS} entries"
            )
        text = str(value)
        encoded_size = len(text.encode("utf-8"))
        if total_diagnostic_bytes + encoded_size > MAX_INTEGRITY_DIAGNOSTIC_BYTES:
            raise IntegrityCheckLimitError(
                f"SQLite integrity diagnostics exceed {MAX_INTEGRITY_DIAGNOSTIC_BYTES} UTF-8 bytes"
            )
        total_diagnostic_bytes += encoded_size
        target.append(text)

    try:
        connection.set_progress_handler(interrupt_expensive_check, INTEGRITY_PROGRESS_INTERVAL)
        handler_installed = True
        pragma = "quick_check" if quick else "integrity_check"
        rows = connection.execute(f"PRAGMA {pragma}({MAX_INTEGRITY_DIAGNOSTICS})")
        for row in rows:
            append_diagnostic(integrity, row[0])
        if not integrity:
            raise IntegrityCheckError("SQLite integrity check returned no diagnostics")

        if include_foreign_keys:
            rows = connection.execute("PRAGMA foreign_key_check")
            for row in rows:
                append_diagnostic(
                    foreign_keys,
                    f"foreign_key:{row[0]}:{row[1]}:{row[2]}:{row[3]}",
                )
    except IntegrityCheckError:
        raise
    except sqlite3.Error as error:
        if budget_exhausted:
            raise IntegrityCheckLimitError(
                "SQLite integrity check exceeded the instruction budget"
            ) from error
        raise IntegrityCheckError("SQLite integrity check failed") from error
    finally:
        if handler_installed:
            try:
                connection.set_progress_handler(None, 0)
            except sqlite3.Error as error:
                raise IntegrityCheckError(
                    "SQLite integrity check could not clear its progress handler"
                ) from error

    integrity.sort()
    foreign_keys.sort()
    return (*integrity, *foreign_keys)


def _preflight_database_snapshot(
    database_path: Path, busy_timeout_ms: int, *, immutable: bool
) -> None:
    parameters = "mode=ro&cache=private"
    if immutable:
        parameters += "&immutable=1"
    try:
        connection = sqlite3.connect(
            f"{database_path.as_uri()}?{parameters}",
            uri=True,
            timeout=busy_timeout_ms / 1_000,
            isolation_level=None,
            check_same_thread=False,
        )
    except sqlite3.Error as error:
        raise MigrationError("existing SQLite database could not be opened read-only") from error

    try:
        connection.row_factory = sqlite3.Row
        _configure_connection_security(connection, busy_timeout_ms)
        connection.execute("PRAGMA query_only = ON")
        diagnostics = _integrity_diagnostics(connection, quick=True, include_foreign_keys=False)
        if diagnostics != ("ok",):
            raise IntegrityCheckError(
                "existing SQLite database failed its preflight integrity check"
            )
        _validate_preflight_schema(connection)
    except IntegrityCheckError, MigrationError:
        raise
    except sqlite3.Error as error:
        raise MigrationError("existing SQLite database preflight failed") from error
    finally:
        connection.close()


def _validate_preflight_schema(connection: sqlite3.Connection) -> None:
    progress_calls = 0
    budget_exhausted = False
    handler_installed = False

    def interrupt_expensive_validation() -> int:
        nonlocal budget_exhausted, progress_calls
        progress_calls += 1
        budget_exhausted = progress_calls > MAX_PREFLIGHT_SCHEMA_PROGRESS_CALLBACKS
        return int(budget_exhausted)

    try:
        connection.set_progress_handler(
            interrupt_expensive_validation, PREFLIGHT_SCHEMA_PROGRESS_INTERVAL
        )
        handler_installed = True
        migration_table = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()
        if migration_table is None:
            raise MigrationError("existing SQLite database is not a PraxisLedger store")
        _validate_installed_schema(connection)
    except IntegrityCheckError, MigrationError:
        raise
    except sqlite3.Error as error:
        if budget_exhausted:
            raise IntegrityCheckLimitError(
                "existing SQLite schema validation exceeded the instruction budget"
            ) from error
        raise MigrationError("existing SQLite database schema validation failed") from error
    finally:
        if handler_installed:
            try:
                connection.set_progress_handler(None, 0)
            except sqlite3.Error as error:
                raise IntegrityCheckError(
                    "SQLite schema validation could not clear its progress handler"
                ) from error


def _existing_regular_sidecar(path: Path) -> bool:
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise MigrationError(f"existing SQLite sidecar must be a regular file: {path.name}")
    return True


def _require_existing_regular_database(path: Path) -> None:
    """Reject special main files before SQLite can perform a blocking open."""

    try:
        mode = os.lstat(path).st_mode
    except OSError as error:
        raise MigrationError(
            f"existing SQLite database could not be inspected: {path.name}"
        ) from error
    if not stat.S_ISREG(mode):
        raise MigrationError(f"existing SQLite database must be a regular file: {path.name}")


def _copy_preflight_file(source: Path, destination: Path, remaining: int) -> int:
    source_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    destination_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    try:
        source_fd = os.open(source, source_flags)
    except OSError as error:
        raise MigrationError(
            f"existing SQLite snapshot file could not be opened: {source.name}"
        ) from error

    try:
        metadata = os.fstat(source_fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise MigrationError(f"existing SQLite snapshot file must be regular: {source.name}")
        if metadata.st_size > remaining:
            raise IntegrityCheckLimitError(
                f"existing SQLite recovery snapshot exceeds {MAX_PREFLIGHT_SNAPSHOT_BYTES} bytes"
            )
        try:
            destination_fd = os.open(destination, destination_flags, 0o600)
        except OSError as error:
            raise MigrationError(
                "private SQLite preflight snapshot could not be created"
            ) from error
        try:
            copied = 0
            while copied < metadata.st_size:
                chunk = os.read(
                    source_fd,
                    min(PREFLIGHT_COPY_CHUNK_BYTES, metadata.st_size - copied),
                )
                if not chunk:
                    raise MigrationError(
                        f"existing SQLite snapshot changed while reading: {source.name}"
                    )
                view = memoryview(chunk)
                while view:
                    written = os.write(destination_fd, view)
                    if written <= 0:
                        raise MigrationError("private SQLite preflight snapshot write failed")
                    view = view[written:]
                copied += len(chunk)
            if os.read(source_fd, 1):
                raise MigrationError(
                    f"existing SQLite snapshot changed while reading: {source.name}"
                )
            return copied
        except OSError as error:
            raise MigrationError("private SQLite preflight snapshot failed") from error
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


def _preflight_existing_database(database_path: Path, busy_timeout_ms: int) -> None:
    """Validate one existing database without mutating it or its sidecars."""

    _require_existing_regular_database(database_path)
    wal_path = Path(f"{database_path}-wal")
    shm_path = Path(f"{database_path}-shm")
    journal_path = Path(f"{database_path}-journal")
    has_wal = _existing_regular_sidecar(wal_path)
    _existing_regular_sidecar(shm_path)
    if _existing_regular_sidecar(journal_path):
        raise MigrationError(
            "existing SQLite rollback journal requires an explicit recovery operation"
        )

    if not has_wal:
        _preflight_database_snapshot(database_path, busy_timeout_ms, immutable=True)
        return

    with tempfile.TemporaryDirectory(prefix="praxisledger-sqlite-preflight-") as temporary:
        snapshot_path = Path(temporary) / "ledger.sqlite3"
        copied = _copy_preflight_file(database_path, snapshot_path, MAX_PREFLIGHT_SNAPSHOT_BYTES)
        _copy_preflight_file(
            wal_path,
            Path(f"{snapshot_path}-wal"),
            MAX_PREFLIGHT_SNAPSHOT_BYTES - copied,
        )
        _preflight_database_snapshot(snapshot_path, busy_timeout_ms, immutable=False)


def _ensure_migration_table(connection: sqlite3.Connection) -> None:
    connection.execute(_MIGRATION_TABLE_SQL)


def _applied_versions(connection: sqlite3.Connection) -> tuple[int, ...]:
    return tuple(version for version, _ in _applied_history(connection))


def _applied_history(connection: sqlite3.Connection) -> tuple[tuple[int, str], ...]:
    summary = connection.execute(
        """
        SELECT count(*), coalesce(sum(
            length(CAST(version AS BLOB)) + length(CAST(name AS BLOB))
        ), 0)
        FROM (
            SELECT version, name
            FROM schema_migrations
            ORDER BY version
            LIMIT ?
        )
        """,
        (MAX_MIGRATION_HISTORY_ENTRIES + 1,),
    ).fetchone()
    if summary is None:
        raise MigrationError("SQLite could not summarize migration history")
    if int(summary[0]) > MAX_MIGRATION_HISTORY_ENTRIES:
        raise MigrationError(
            f"database has more than {MAX_MIGRATION_HISTORY_ENTRIES} migration entries"
        )
    if int(summary[1]) > MAX_MIGRATION_HISTORY_BYTES:
        raise MigrationError(
            f"database migration history exceeds {MAX_MIGRATION_HISTORY_BYTES} stored bytes"
        )
    rows = connection.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version LIMIT ?",
        (MAX_MIGRATION_HISTORY_ENTRIES + 1,),
    ).fetchall()
    if len(rows) > MAX_MIGRATION_HISTORY_ENTRIES:
        raise MigrationError(
            f"database has more than {MAX_MIGRATION_HISTORY_ENTRIES} migration entries"
        )
    history: list[tuple[int, str]] = []
    for row in rows:
        version, name = row
        if type(version) is not int:
            raise MigrationError("database migration history contains a non-integer version")
        if not isinstance(name, str):
            raise MigrationError("database migration history contains a non-text name")
        history.append((version, name))
    return tuple(history)


def _validate_migration_chain(migrations: Sequence[Migration]) -> None:
    versions = tuple(migration.version for migration in migrations)
    if versions != tuple(range(1, len(migrations) + 1)):
        raise MigrationError(f"migration versions must be contiguous from 1: {versions!r}")
    names = tuple(migration.name for migration in migrations)
    if len(set(names)) != len(names):
        raise MigrationError("migration names must be unique")


def _apply_migrations(
    connection: sqlite3.Connection, migrations: Sequence[Migration] = _MIGRATIONS
) -> None:
    _validate_migration_chain(migrations)
    _validate_applied_history(connection, migrations)

    for migration in migrations:
        transaction_started = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            transaction_started = True
            current = _validate_applied_history(connection, migrations)
            if migration.version in current:
                connection.execute("COMMIT")
                transaction_started = False
                continue
            expected_previous = migration.version - 1
            current_version = current[-1] if current else 0
            if current_version != expected_previous:
                raise MigrationError(
                    f"cannot apply migration {migration.version} after {current_version}"
                )
            for statement in migration.statements:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, _utc_now()),
            )
            connection.execute("COMMIT")
            transaction_started = False
        except BaseException as error:
            if transaction_started:
                connection.execute("ROLLBACK")
            if not isinstance(error, Exception):
                raise
            if isinstance(error, MigrationError):
                raise
            raise MigrationError(
                f"migration {migration.version} ({migration.name}) failed"
            ) from error


def _validate_applied_history(
    connection: sqlite3.Connection, migrations: Sequence[Migration]
) -> tuple[int, ...]:
    history = _applied_history(connection)
    applied = tuple(version for version, _ in history)
    expected_by_version = {migration.version: migration.name for migration in migrations}
    if any(version not in expected_by_version for version in applied):
        raise MigrationError(f"database has unknown migration versions: {applied!r}")
    for version, name in history:
        expected_name = expected_by_version[version]
        if name != expected_name:
            raise MigrationError(
                f"database migration {version} name mismatch: "
                f"expected {expected_name!r}, found {name!r}"
            )
    if applied and applied != tuple(range(1, max(applied) + 1)):
        raise MigrationError(f"database migration history has gaps: {applied!r}")
    return applied


def _read_pragma(connection: sqlite3.Connection, name: str) -> object:
    row = connection.execute(f"PRAGMA {name}").fetchone()
    if row is None:
        raise MigrationError(f"SQLite returned no value for PRAGMA {name}")
    return row[0]


def _read_int_pragma(connection: sqlite3.Connection, name: str) -> int:
    value = _read_pragma(connection, name)
    if not isinstance(value, int):
        raise MigrationError(f"SQLite returned a non-integer value for PRAGMA {name}")
    return value


def _is_sqlite_word_character(character: str) -> bool:
    """Match SQLite's unquoted identifier and numeric-token characters."""

    return (
        "0" <= character <= "9"
        or "A" <= character <= "Z"
        or "a" <= character <= "z"
        or character in {"_", "$"}
        or ord(character) >= 0x80
    )


def _normalize_schema_sql(sql: str) -> str:
    """Tokenize stored DDL so formatting does not change a schema fingerprint."""

    tokens: list[str] = []
    index = 0
    while index < len(sql):
        character = sql[index]
        if character in _SQLITE_WHITESPACE or character == ";":
            index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            index = len(sql) if newline < 0 else newline + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            if end < 0:
                raise MigrationError("stored schema contains an unterminated SQL comment")
            index = end + 2
            continue
        if character in {"'", '"', "`"}:
            quote = character
            end = index + 1
            while end < len(sql):
                if sql[end] == quote:
                    if end + 1 < len(sql) and sql[end + 1] == quote:
                        end += 2
                        continue
                    end += 1
                    break
                end += 1
            else:
                raise MigrationError("stored schema contains an unterminated SQL quote")
            tokens.append(sql[index:end])
            index = end
            continue
        if character == "[":
            end = sql.find("]", index + 1)
            if end < 0:
                raise MigrationError("stored schema contains an unterminated SQL identifier")
            tokens.append(sql[index : end + 1])
            index = end + 1
            continue
        if _is_sqlite_word_character(character):
            end = index + 1
            while end < len(sql) and _is_sqlite_word_character(sql[end]):
                end += 1
            tokens.append(sql[index:end].translate(_SQLITE_ASCII_LOWER_TRANSLATION))
            index = end
            continue
        two_character_operator = sql[index : index + 2]
        if two_character_operator in {"<=", ">=", "<>", "!=", "==", "||", "<<", ">>"}:
            tokens.append(two_character_operator)
            index += 2
            continue
        tokens.append(character)
        index += 1
    return " ".join(tokens)


def _schema_document(connection: sqlite3.Connection) -> dict[str, object]:
    summary = connection.execute(
        """
        SELECT count(*), coalesce(sum(
            length(CAST(type AS BLOB))
            + length(CAST(name AS BLOB))
            + length(CAST(tbl_name AS BLOB))
            + coalesce(length(CAST(sql AS BLOB)), 0)
        ), 0)
        FROM (
            SELECT type, name, tbl_name, sql
            FROM sqlite_schema
            WHERE name NOT LIKE 'sqlite_%'
            ORDER BY type, name, tbl_name
            LIMIT ?
        )
        """,
        (MAX_SCHEMA_OBJECTS + 1,),
    ).fetchone()
    if summary is None:
        raise MigrationError("SQLite could not summarize installed schema")
    if int(summary[0]) > MAX_SCHEMA_OBJECTS:
        raise MigrationError(f"database has more than {MAX_SCHEMA_OBJECTS} schema objects")
    if int(summary[1]) > MAX_SCHEMA_TEXT_BYTES:
        raise MigrationError(f"database schema exceeds {MAX_SCHEMA_TEXT_BYTES} stored bytes")
    schema_rows = connection.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_schema
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name, tbl_name
        LIMIT ?
        """,
        (MAX_SCHEMA_OBJECTS + 1,),
    ).fetchall()
    if len(schema_rows) > MAX_SCHEMA_OBJECTS:
        raise MigrationError(f"database has more than {MAX_SCHEMA_OBJECTS} schema objects")
    migrations = _applied_history(connection)
    return {
        "migrations": [[version, name] for version, name in migrations],
        "schema": [
            [
                str(row[0]),
                str(row[1]),
                str(row[2]),
                _normalize_schema_sql(str(row[3])),
            ]
            for row in schema_rows
        ],
    }


def _schema_fingerprint(connection: sqlite3.Connection) -> str:
    payload = json.dumps(
        _schema_document(connection), separators=(",", ":"), sort_keys=True
    ).encode()
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _installed_schema_snapshot(
    connection: sqlite3.Connection, migrations: Sequence[Migration]
) -> tuple[tuple[int, ...], str]:
    transaction_started = False
    try:
        connection.execute("BEGIN")
        transaction_started = True
        applied = _validate_applied_history(connection, migrations)
        fingerprint = _schema_fingerprint(connection)
        connection.execute("COMMIT")
        transaction_started = False
        return applied, fingerprint
    except BaseException:
        if transaction_started:
            connection.execute("ROLLBACK")
        raise


def _validate_installed_schema(
    connection: sqlite3.Connection, migrations: Sequence[Migration] = _MIGRATIONS
) -> None:
    applied, installed_fingerprint = _installed_schema_snapshot(connection, migrations)
    expected = sqlite3.connect(":memory:", isolation_level=None)
    try:
        _ensure_migration_table(expected)
        _apply_migrations(expected, migrations[: len(applied)])
        expected_fingerprint = _schema_fingerprint(expected)
    finally:
        expected.close()

    if installed_fingerprint != expected_fingerprint:
        raise MigrationError(
            "database schema does not match recorded migration history: "
            f"expected {expected_fingerprint}, found {installed_fingerprint}"
        )


def _canonical_json(value: object) -> str:
    return json.dumps(
        value, allow_nan=False, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )


def _stored_utf8(value: object, path: str) -> str:
    if not isinstance(value, bytes):
        raise IngestionStorageError(f"stored {path} is not bounded byte text")
    if len(value) > MAX_JSON_DOCUMENT_BYTES:
        raise IngestionStorageError(f"stored {path} exceeds {MAX_JSON_DOCUMENT_BYTES} UTF-8 bytes")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as error:
        raise IngestionStorageError(f"stored {path} is not valid UTF-8") from error


def _stored_json_object(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, bytes):
        raise IngestionStorageError(f"stored {path} is not bounded JSON bytes")
    try:
        return cast(
            dict[str, object],
            parse_json_document(value, source=f"stored {path}"),
        )
    except IngestionError as error:
        raise IngestionStorageError(
            f"stored {path} is not canonical bounded JSON: {error}"
        ) from error


def _sum_stored_lengths(rows: Iterable[sqlite3.Row], path: str, *, initial: int = 0) -> int:
    total = initial
    for row in rows:
        for value in row:
            if type(value) is not int or value < 0:
                raise IngestionStorageError(f"stored {path} has an invalid byte length")
            total += value
            if total > MAX_JSON_DOCUMENT_BYTES:
                raise IngestionStorageError(
                    f"stored {path} exceeds {MAX_JSON_DOCUMENT_BYTES} aggregate bytes"
                )
    return total


def _select_artifact(connection: sqlite3.Connection, digest: str) -> ArtifactRecord | None:
    size_row = connection.execute(
        """
        SELECT length(CAST(digest AS BLOB)),
               length(CAST(media_type AS BLOB)),
               length(CAST(storage_encoding AS BLOB)),
               length(CAST(created_at AS BLOB)),
               length(CAST(provenance_json AS BLOB)),
               length(CAST(metadata_json AS BLOB))
        FROM artifacts
        WHERE digest = ?
        """,
        (digest,),
    ).fetchone()
    if size_row is None:
        return None
    _sum_stored_lengths((size_row,), f"artifact {digest}")

    row = connection.execute(
        """
        SELECT CAST(digest AS BLOB) AS digest,
               CAST(media_type AS BLOB) AS media_type,
               original_byte_size,
               stored_byte_size,
               CAST(storage_encoding AS BLOB) AS storage_encoding,
               CAST(created_at AS BLOB) AS created_at,
               CAST(provenance_json AS BLOB) AS provenance_json,
               CAST(metadata_json AS BLOB) AS metadata_json
        FROM artifacts
        WHERE digest = ?
        """,
        (digest,),
    ).fetchone()
    if row is None:
        return None
    document: dict[str, object] = {
        "schema_version": "praxisledger.artifact/v1",
        "digest": _stored_utf8(row["digest"], "artifact digest"),
        "media_type": _stored_utf8(row["media_type"], "artifact media type"),
        "original_byte_size": int(row["original_byte_size"]),
        "stored_byte_size": int(row["stored_byte_size"]),
        "storage_encoding": _stored_utf8(row["storage_encoding"], "artifact encoding"),
        "created_at": _stored_utf8(row["created_at"], "artifact created_at"),
        "provenance": _stored_json_object(row["provenance_json"], "artifact provenance"),
        "metadata": _stored_json_object(row["metadata_json"], "artifact metadata"),
    }
    try:
        return validate_artifact_document(document)
    except IngestionError as error:
        raise IngestionStorageError(f"stored artifact {digest} is not canonical v1") from error


def _select_event(connection: sqlite3.Connection, event_id: str) -> EvidenceEventRecord | None:
    exists = connection.execute(
        "SELECT 1 FROM evidence_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if exists is None:
        return None

    artifact_probe = connection.execute(
        """
        SELECT 1
        FROM event_artifacts
        WHERE event_id = ?
        LIMIT ?
        """,
        (event_id, MAX_ARTIFACT_REFERENCES + 1),
    ).fetchall()
    artifact_count = len(artifact_probe)
    if artifact_count > MAX_ARTIFACT_REFERENCES:
        raise IngestionStorageError(
            f"stored event {event_id} has more than {MAX_ARTIFACT_REFERENCES} artifact references"
        )
    observation_probe = connection.execute(
        """
        SELECT 1
        FROM observations
        WHERE event_id = ?
        LIMIT ?
        """,
        (event_id, MAX_OBSERVATIONS + 1),
    ).fetchall()
    observation_count = len(observation_probe)
    if observation_count > MAX_OBSERVATIONS:
        raise IngestionStorageError(
            f"stored event {event_id} has more than {MAX_OBSERVATIONS} observations"
        )
    entity_limit = MAX_TOTAL_REFERENCES - artifact_count
    entity_probe = connection.execute(
        """
        SELECT 1
        FROM observation_entities
        WHERE event_id = ?
        LIMIT ?
        """,
        (event_id, entity_limit + 1),
    ).fetchall()
    entity_count = len(entity_probe)
    if entity_count > entity_limit:
        raise IngestionStorageError(
            f"stored event {event_id} has more than {MAX_TOTAL_REFERENCES} total references"
        )
    oversized_entity_group = connection.execute(
        """
        SELECT observation_id
        FROM observation_entities
        WHERE event_id = ?
        GROUP BY observation_id
        HAVING count(*) > ?
        LIMIT 1
        """,
        (event_id, MAX_ENTITY_REFERENCES_PER_OBSERVATION),
    ).fetchone()
    if oversized_entity_group is not None:
        raise IngestionStorageError(
            f"stored event {event_id} has an observation with more than "
            f"{MAX_ENTITY_REFERENCES_PER_OBSERVATION} entity references"
        )

    event_size_row = connection.execute(
        """
        SELECT length(CAST(event_id AS BLOB)),
               length(CAST(event_type AS BLOB)),
               length(CAST(observed_at AS BLOB)),
               length(CAST(recorded_at AS BLOB)),
               length(CAST(source_json AS BLOB)),
               length(CAST(metadata_json AS BLOB))
        FROM evidence_events
        WHERE event_id = ?
        """,
        (event_id,),
    ).fetchone()
    if event_size_row is None:
        return None
    raw_bytes = _sum_stored_lengths((event_size_row,), f"event {event_id}")
    artifact_size_rows = connection.execute(
        """
        SELECT length(CAST(digest AS BLOB))
        FROM event_artifacts
        WHERE event_id = ?
        ORDER BY ordinal
        LIMIT ?
        """,
        (event_id, MAX_ARTIFACT_REFERENCES + 1),
    ).fetchall()
    observation_size_rows = connection.execute(
        """
        SELECT length(CAST(observation_id AS BLOB)),
               length(CAST(kind AS BLOB)),
               length(CAST(body AS BLOB)),
               length(CAST(attributes_json AS BLOB))
        FROM observations
        WHERE event_id = ?
        ORDER BY ordinal
        LIMIT ?
        """,
        (event_id, MAX_OBSERVATIONS + 1),
    ).fetchall()
    entity_size_rows = connection.execute(
        """
        SELECT length(CAST(observation_id AS BLOB)),
               length(CAST(entity_id AS BLOB))
        FROM observation_entities
        WHERE event_id = ?
        ORDER BY observation_id, ordinal
        LIMIT ?
        """,
        (event_id, entity_limit + 1),
    ).fetchall()
    raw_bytes = _sum_stored_lengths(artifact_size_rows, f"event {event_id}", initial=raw_bytes)
    raw_bytes = _sum_stored_lengths(observation_size_rows, f"event {event_id}", initial=raw_bytes)
    _sum_stored_lengths(entity_size_rows, f"event {event_id}", initial=raw_bytes)

    row = connection.execute(
        """
        SELECT CAST(event_id AS BLOB) AS event_id,
               CAST(event_type AS BLOB) AS event_type,
               CAST(observed_at AS BLOB) AS observed_at,
               CAST(recorded_at AS BLOB) AS recorded_at,
               CAST(source_json AS BLOB) AS source_json,
               CAST(metadata_json AS BLOB) AS metadata_json
        FROM evidence_events
        WHERE event_id = ?
        """,
        (event_id,),
    ).fetchone()
    if row is None:
        return None

    artifact_rows = connection.execute(
        """
        SELECT CAST(digest AS BLOB) AS digest
        FROM event_artifacts
        WHERE event_id = ?
        ORDER BY ordinal
        LIMIT ?
        """,
        (event_id, MAX_ARTIFACT_REFERENCES + 1),
    ).fetchall()
    observation_rows = connection.execute(
        """
        SELECT CAST(observation_id AS BLOB) AS observation_id,
               CAST(kind AS BLOB) AS kind,
               CAST(body AS BLOB) AS body,
               CAST(attributes_json AS BLOB) AS attributes_json
        FROM observations
        WHERE event_id = ?
        ORDER BY ordinal
        LIMIT ?
        """,
        (event_id, MAX_OBSERVATIONS + 1),
    ).fetchall()
    entity_rows = connection.execute(
        """
        SELECT CAST(observation_id AS BLOB) AS observation_id,
               CAST(entity_id AS BLOB) AS entity_id
        FROM observation_entities
        WHERE event_id = ?
        ORDER BY observation_id, ordinal
        LIMIT ?
        """,
        (event_id, entity_limit + 1),
    ).fetchall()
    if len(artifact_rows) > MAX_ARTIFACT_REFERENCES:
        raise IngestionStorageError(f"stored event {event_id} artifact references changed")
    if len(observation_rows) > MAX_OBSERVATIONS:
        raise IngestionStorageError(f"stored event {event_id} observations changed")
    if len(entity_rows) > entity_limit:
        raise IngestionStorageError(f"stored event {event_id} entity references changed")
    entities_by_observation: dict[str, list[str]] = {}
    for entity_row in entity_rows:
        entity_observation_id = _stored_utf8(entity_row["observation_id"], "entity observation ID")
        entities_by_observation.setdefault(entity_observation_id, []).append(
            _stored_utf8(entity_row["entity_id"], "entity ID")
        )

    observations: list[object] = []
    for observation_row in observation_rows:
        observation_id = _stored_utf8(observation_row["observation_id"], "observation ID")
        observations.append(
            {
                "observation_id": observation_id,
                "kind": _stored_utf8(observation_row["kind"], "observation kind"),
                "body": _stored_utf8(observation_row["body"], "observation body"),
                "entity_ids": entities_by_observation.get(observation_id, []),
                "attributes": _stored_json_object(
                    observation_row["attributes_json"], "observation attributes"
                ),
            }
        )

    document: dict[str, object] = {
        "schema_version": "praxisledger.evidence_event/v1",
        "event_id": _stored_utf8(row["event_id"], "event ID"),
        "event_type": _stored_utf8(row["event_type"], "event type"),
        "observed_at": _stored_utf8(row["observed_at"], "event observed_at"),
        "recorded_at": _stored_utf8(row["recorded_at"], "event recorded_at"),
        "source": _stored_json_object(row["source_json"], "event source"),
        "artifact_digests": [
            _stored_utf8(artifact_row["digest"], "event artifact digest")
            for artifact_row in artifact_rows
        ],
        "observations": observations,
        "metadata": _stored_json_object(row["metadata_json"], "event metadata"),
    }
    try:
        return validate_event_document(document)
    except IngestionError as error:
        raise IngestionStorageError(f"stored event {event_id} is not canonical v1") from error


def _missing_ids(
    connection: sqlite3.Connection,
    table: Literal["artifacts", "entities"],
    column: Literal["digest", "entity_id"],
    values: Sequence[str],
) -> tuple[str, ...]:
    if not values:
        return ()
    found: set[str] = set()
    for start in range(0, len(values), 500):
        chunk = tuple(values[start : start + 500])
        placeholders = ",".join("?" for _ in chunk)
        rows = connection.execute(
            f"SELECT {column} FROM {table} WHERE {column} IN ({placeholders})", chunk
        ).fetchall()
        found.update(str(row[0]) for row in rows)
    return tuple(sorted(set(values) - found))


_LEDGER_REVISION_TABLES: Final[tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]] = (
    (
        "artifacts",
        (
            "digest",
            "media_type",
            "original_byte_size",
            "stored_byte_size",
            "storage_encoding",
            "created_at",
            "provenance_json",
            "metadata_json",
        ),
        ("digest",),
    ),
    (
        "evidence_events",
        ("event_id", "event_type", "observed_at", "recorded_at", "source_json", "metadata_json"),
        ("event_id",),
    ),
    (
        "observations",
        ("event_id", "observation_id", "kind", "body", "attributes_json", "ordinal"),
        ("event_id", "ordinal", "observation_id"),
    ),
    (
        "entities",
        ("entity_id", "entity_type", "name", "first_observed_at", "attributes_json"),
        ("entity_id",),
    ),
    (
        "event_artifacts",
        ("event_id", "digest", "ordinal"),
        ("event_id", "ordinal", "digest"),
    ),
    (
        "observation_entities",
        ("event_id", "observation_id", "entity_id", "ordinal"),
        ("event_id", "observation_id", "ordinal", "entity_id"),
    ),
    (
        "entity_aliases",
        ("entity_id", "alias", "ordinal"),
        ("entity_id", "ordinal", "alias"),
    ),
)


def _bounded_summary(
    row: sqlite3.Row | tuple[object, ...] | None,
    path: str,
    *,
    max_records: int,
    max_bytes: int,
) -> tuple[int, int]:
    if row is None or len(row) != 2 or type(row[0]) is not int or type(row[1]) is not int:
        raise RetrievalStorageError(f"stored {path} has an invalid size summary")
    record_count = row[0]
    byte_count = row[1]
    if record_count < 0 or byte_count < 0:
        raise RetrievalStorageError(f"stored {path} has a negative size summary")
    if record_count > max_records:
        raise RetrievalResourceLimitError(f"stored {path} has more than {max_records} records")
    if byte_count > max_bytes:
        raise RetrievalResourceLimitError(f"stored {path} exceeds {max_bytes} aggregate bytes")
    return record_count, byte_count


def _ledger_revision_preflight(connection: sqlite3.Connection) -> None:
    total_records = 0
    total_bytes = 0
    for table_name, columns, _ in _LEDGER_REVISION_TABLES:
        remaining_records = MAX_LEDGER_RECORDS - total_records
        remaining_bytes = MAX_LEDGER_BYTES - total_bytes
        selected_columns = ", ".join(columns)
        byte_expression = " + ".join(
            f"coalesce(length(CAST({column} AS BLOB)), 0)" for column in columns
        )
        row = connection.execute(
            f"""
            SELECT count(*), coalesce(sum({byte_expression}), 0)
            FROM (
                SELECT {selected_columns} FROM {table_name} LIMIT ?
            )
            """,
            (remaining_records + 1,),
        ).fetchone()
        record_count, byte_count = _bounded_summary(
            row,
            "canonical ledger state",
            max_records=remaining_records,
            max_bytes=remaining_bytes,
        )
        total_records += record_count
        total_bytes += byte_count


def _ledger_revision(connection: sqlite3.Connection) -> str:
    """Hash ordered logical state while deliberately excluding rebuildable projections."""

    _ledger_revision_preflight(connection)
    digest = hashlib.sha256()
    header = b'{"schema_version":"praxisledger.ledger-revision/v1"}\n'
    digest.update(header)
    encoded_bytes = len(header)
    try:
        for table_name, columns, ordering in _LEDGER_REVISION_TABLES:
            marker = canonical_json({"table": table_name}).encode("utf-8") + b"\n"
            encoded_bytes += len(marker)
            if encoded_bytes > MAX_LEDGER_BYTES:
                raise RetrievalResourceLimitError(
                    f"canonical ledger state exceeds {MAX_LEDGER_BYTES} serialized bytes"
                )
            digest.update(marker)
            statement = (
                f"SELECT {', '.join(columns)} FROM {table_name} ORDER BY {', '.join(ordering)}"
            )
            for row in connection.execute(statement):
                encoded = canonical_json(list(row)).encode("utf-8") + b"\n"
                encoded_bytes += len(encoded)
                if encoded_bytes > MAX_LEDGER_BYTES:
                    raise RetrievalResourceLimitError(
                        f"canonical ledger state exceeds {MAX_LEDGER_BYTES} serialized bytes"
                    )
                digest.update(encoded)
    except RetrievalError:
        raise
    except (OverflowError, TypeError, ValueError, sqlite3.Error) as error:
        raise RetrievalStorageError("could not fingerprint canonical ledger state") from error
    return f"sha256:{digest.hexdigest()}"


def _sum_blob_bytes(values: Iterable[object], path: str) -> None:
    total = 0
    for value in values:
        if not isinstance(value, bytes):
            raise RetrievalStorageError(f"stored {path} is not bounded byte text")
        total += len(value)
        if total > MAX_JSON_DOCUMENT_BYTES:
            raise RetrievalResourceLimitError(
                f"stored {path} exceeds {MAX_JSON_DOCUMENT_BYTES} aggregate bytes"
            )


def _bounded_blob_rows(
    connection: sqlite3.Connection,
    *,
    summary_statement: str,
    rows_statement: str,
    parameters: Sequence[object],
    path: str,
    max_records: int,
) -> tuple[sqlite3.Row, ...]:
    expected_count, _ = _bounded_summary(
        connection.execute(summary_statement, parameters).fetchone(),
        path,
        max_records=max_records,
        max_bytes=MAX_JSON_DOCUMENT_BYTES,
    )
    rows = tuple(connection.execute(rows_statement, parameters).fetchall())
    if len(rows) != expected_count:
        raise RetrievalStorageError(f"stored {path} changed during bounded read")
    _sum_blob_bytes((value for row in rows for value in row), path)
    return rows


def _stored_json_value(value: object, path: str) -> object:
    if not isinstance(value, bytes):
        raise RetrievalStorageError(f"stored {path} is not bounded JSON bytes")
    wrapped = b'{"value":' + value + b"}"
    try:
        return parse_json_document(wrapped, source=f"stored {path}")["value"]
    except IngestionError as error:
        raise RetrievalStorageError(f"stored {path} is not canonical bounded JSON") from error


def _bounded_exact_content(value: object, source_ref: str) -> str:
    try:
        content = canonical_json(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise RetrievalStorageError(f"exact source {source_ref} is not canonical JSON") from error
    if len(content.encode("utf-8")) > MAX_JSON_DOCUMENT_BYTES:
        raise RetrievalResourceLimitError(
            f"exact source {source_ref} exceeds {MAX_JSON_DOCUMENT_BYTES} UTF-8 bytes"
        )
    return content


def _bounded_subject_references(
    connection: sqlite3.Connection, subject_kind: str, subject_id: str
) -> tuple[str, ...]:
    rows = _bounded_blob_rows(
        connection,
        summary_statement="""
            SELECT count(*), coalesce(sum(
                length(event_id) + length(observation_id)
            ), 0)
            FROM (
                SELECT CAST(event_id AS BLOB) AS event_id,
                       CAST(observation_id AS BLOB) AS observation_id
                FROM evidence_links
                WHERE subject_kind = ? AND subject_id = ?
                ORDER BY ordinal, event_id, observation_id
                LIMIT 257
            )
        """,
        rows_statement="""
            SELECT CAST(event_id AS BLOB) AS event_id,
                   CAST(observation_id AS BLOB) AS observation_id
            FROM evidence_links
            WHERE subject_kind = ? AND subject_id = ?
            ORDER BY ordinal, event_id, observation_id
            LIMIT 257
        """,
        parameters=(subject_kind, subject_id),
        path=f"exact {subject_kind} {subject_id} evidence references",
        max_records=256,
    )
    return tuple(
        f"observation:{_stored_utf8(row['event_id'], 'evidence event ID')}:"
        f"{_stored_utf8(row['observation_id'], 'evidence observation ID')}"
        for row in rows
    )


def _metadata_matches(metadata: SourceMetadata, filters: RetrievalFilters) -> bool:
    return (
        (not filters.media_types or metadata.media_type in filters.media_types)
        and (not filters.event_types or metadata.event_type in filters.event_types)
        and (
            not filters.observation_kinds or metadata.observation_kind in filters.observation_kinds
        )
    )


def _exact_record(
    connection: sqlite3.Connection, selector: ExactSelector, filters: RetrievalFilters
) -> ExactRecord | None:
    source_ref = selector.source_ref
    if selector.kind == "artifact":
        artifact = _select_artifact(connection, selector.source_id)
        if artifact is None:
            return None
        metadata = SourceMetadata(media_type=artifact.media_type)
        content = _bounded_exact_content(artifact.as_dict(), source_ref)
        citations = (source_ref,)
    elif selector.kind == "event":
        event = _select_event(connection, selector.source_id)
        if event is None:
            return None
        metadata = SourceMetadata(event_type=event.event_type)
        content = _bounded_exact_content(event.as_dict(), source_ref)
        citations = (source_ref,)
    elif selector.kind == "observation":
        if selector.event_id is None:
            raise RetrievalStorageError("validated observation selector lost its event ID")
        event = _select_event(connection, selector.event_id)
        if event is None:
            return None
        observation = next(
            (item for item in event.observations if item.observation_id == selector.source_id),
            None,
        )
        if observation is None:
            return None
        metadata = SourceMetadata(event_type=event.event_type, observation_kind=observation.kind)
        content = observation.body
        citations = (source_ref,)
    elif selector.kind == "entity":
        entity_count, _ = _bounded_summary(
            connection.execute(
                """
                SELECT count(*), coalesce(sum(
                    length(CAST(entity_id AS BLOB))
                    + length(CAST(entity_type AS BLOB))
                    + length(CAST(name AS BLOB))
                    + length(CAST(first_observed_at AS BLOB))
                    + length(CAST(attributes_json AS BLOB))
                ), 0)
                FROM entities WHERE entity_id = ?
                """,
                (selector.source_id,),
            ).fetchone(),
            f"entity {selector.source_id}",
            max_records=1,
            max_bytes=MAX_JSON_DOCUMENT_BYTES,
        )
        if entity_count == 0:
            return None
        row = connection.execute(
            """
            SELECT CAST(entity_id AS BLOB) AS entity_id,
                   CAST(entity_type AS BLOB) AS entity_type,
                   CAST(name AS BLOB) AS name,
                   CAST(first_observed_at AS BLOB) AS first_observed_at,
                   CAST(attributes_json AS BLOB) AS attributes_json
            FROM entities WHERE entity_id = ?
            """,
            (selector.source_id,),
        ).fetchone()
        if row is None:
            raise RetrievalStorageError(f"entity {selector.source_id} changed during bounded read")
        _sum_blob_bytes(row, f"entity {selector.source_id}")
        alias_rows = _bounded_blob_rows(
            connection,
            summary_statement="""
                SELECT count(*), coalesce(sum(length(alias)), 0)
                FROM (
                    SELECT CAST(alias AS BLOB) AS alias
                    FROM entity_aliases
                    WHERE entity_id = ? ORDER BY ordinal, alias LIMIT 513
                )
            """,
            rows_statement="""
                SELECT CAST(alias AS BLOB) AS alias
                FROM entity_aliases
                WHERE entity_id = ? ORDER BY ordinal, alias LIMIT 513
            """,
            parameters=(selector.source_id,),
            path=f"entity {selector.source_id} aliases",
            max_records=512,
        )
        aliases = [_stored_utf8(alias["alias"], "entity alias") for alias in alias_rows]
        references = _bounded_subject_references(connection, "entity", selector.source_id)
        content = _bounded_exact_content(
            {
                "entity_id": _stored_utf8(row["entity_id"], "entity ID"),
                "entity_type": _stored_utf8(row["entity_type"], "entity type"),
                "name": _stored_utf8(row["name"], "entity name"),
                "first_observed_at": _stored_utf8(
                    row["first_observed_at"], "entity first_observed_at"
                ),
                "aliases": aliases,
                "attributes": _stored_json_object(row["attributes_json"], "entity attributes"),
                "evidence_refs": list(references),
            },
            source_ref,
        )
        metadata = SourceMetadata()
        citations = references or (source_ref,)
    elif selector.kind == "edge":
        edge_count, _ = _bounded_summary(
            connection.execute(
                """
                SELECT count(*), coalesce(sum(
                    length(CAST(edge_id AS BLOB))
                    + length(CAST(source_entity_id AS BLOB))
                    + length(CAST(target_entity_id AS BLOB))
                    + length(CAST(relation_type AS BLOB))
                    + length(CAST(valid_from AS BLOB))
                    + coalesce(length(CAST(valid_until AS BLOB)), 0)
                    + length(CAST(confidence AS BLOB))
                    + length(CAST(status AS BLOB))
                ), 0)
                FROM graph_edges WHERE edge_id = ?
                """,
                (selector.source_id,),
            ).fetchone(),
            f"edge {selector.source_id}",
            max_records=1,
            max_bytes=MAX_JSON_DOCUMENT_BYTES,
        )
        if edge_count == 0:
            return None
        row = connection.execute(
            """
            SELECT CAST(edge_id AS BLOB) AS edge_id,
                   CAST(source_entity_id AS BLOB) AS source_entity_id,
                   CAST(target_entity_id AS BLOB) AS target_entity_id,
                   CAST(relation_type AS BLOB) AS relation_type,
                   CAST(valid_from AS BLOB) AS valid_from,
                   CAST(valid_until AS BLOB) AS valid_until,
                   confidence,
                   CAST(status AS BLOB) AS status
            FROM graph_edges WHERE edge_id = ?
            """,
            (selector.source_id,),
        ).fetchone()
        if row is None:
            raise RetrievalStorageError(f"edge {selector.source_id} changed during bounded read")
        _sum_blob_bytes(
            (value for value in row if isinstance(value, bytes)),
            f"edge {selector.source_id}",
        )
        supersession_rows = _bounded_blob_rows(
            connection,
            summary_statement="""
                SELECT count(*), coalesce(sum(length(superseded_edge_id)), 0)
                FROM (
                    SELECT CAST(superseded_edge_id AS BLOB) AS superseded_edge_id
                    FROM edge_supersessions
                    WHERE edge_id = ? ORDER BY superseded_edge_id LIMIT 257
                )
            """,
            rows_statement="""
                SELECT CAST(superseded_edge_id AS BLOB) AS superseded_edge_id
                FROM edge_supersessions
                WHERE edge_id = ? ORDER BY superseded_edge_id LIMIT 257
            """,
            parameters=(selector.source_id,),
            path=f"edge {selector.source_id} supersessions",
            max_records=256,
        )
        supersedes = [
            _stored_utf8(item["superseded_edge_id"], "superseded edge ID")
            for item in supersession_rows
        ]
        references = _bounded_subject_references(connection, "edge", selector.source_id)
        content = _bounded_exact_content(
            {
                "edge_id": _stored_utf8(row["edge_id"], "edge ID"),
                "source_entity_id": _stored_utf8(row["source_entity_id"], "edge source entity ID"),
                "target_entity_id": _stored_utf8(row["target_entity_id"], "edge target entity ID"),
                "relation_type": _stored_utf8(row["relation_type"], "edge relation type"),
                "valid_from": _stored_utf8(row["valid_from"], "edge valid_from"),
                "valid_until": (
                    None
                    if row["valid_until"] is None
                    else _stored_utf8(row["valid_until"], "edge valid_until")
                ),
                "confidence": float(row["confidence"]),
                "status": _stored_utf8(row["status"], "edge status"),
                "supersedes_edge_ids": supersedes,
                "evidence_refs": list(references),
            },
            source_ref,
        )
        metadata = SourceMetadata()
        citations = references or (source_ref,)
    else:
        claim_count, _ = _bounded_summary(
            connection.execute(
                """
                SELECT count(*), coalesce(sum(
                    length(CAST(claim_id AS BLOB))
                    + length(CAST(subject_entity_id AS BLOB))
                    + length(CAST(predicate AS BLOB))
                    + length(CAST(object_kind AS BLOB))
                    + coalesce(length(CAST(object_entity_id AS BLOB)), 0)
                    + coalesce(length(CAST(object_json AS BLOB)), 0)
                    + length(CAST(valid_from AS BLOB))
                    + coalesce(length(CAST(valid_until AS BLOB)), 0)
                    + length(CAST(confidence AS BLOB))
                    + length(CAST(status AS BLOB))
                    + length(CAST(derived_at AS BLOB))
                ), 0)
                FROM claims WHERE claim_id = ?
                """,
                (selector.source_id,),
            ).fetchone(),
            f"claim {selector.source_id}",
            max_records=1,
            max_bytes=MAX_JSON_DOCUMENT_BYTES,
        )
        if claim_count == 0:
            return None
        row = connection.execute(
            """
            SELECT CAST(claim_id AS BLOB) AS claim_id,
                   CAST(subject_entity_id AS BLOB) AS subject_entity_id,
                   CAST(predicate AS BLOB) AS predicate,
                   CAST(object_kind AS BLOB) AS object_kind,
                   CAST(object_entity_id AS BLOB) AS object_entity_id,
                   CAST(object_json AS BLOB) AS object_json,
                   CAST(valid_from AS BLOB) AS valid_from,
                   CAST(valid_until AS BLOB) AS valid_until,
                   confidence,
                   CAST(status AS BLOB) AS status,
                   CAST(derived_at AS BLOB) AS derived_at
            FROM claims WHERE claim_id = ?
            """,
            (selector.source_id,),
        ).fetchone()
        if row is None:
            raise RetrievalStorageError(f"claim {selector.source_id} changed during bounded read")
        _sum_blob_bytes(
            (value for value in row if isinstance(value, bytes)),
            f"claim {selector.source_id}",
        )
        supersession_rows = _bounded_blob_rows(
            connection,
            summary_statement="""
                SELECT count(*), coalesce(sum(length(superseded_claim_id)), 0)
                FROM (
                    SELECT CAST(superseded_claim_id AS BLOB) AS superseded_claim_id
                    FROM claim_supersessions
                    WHERE claim_id = ? ORDER BY superseded_claim_id LIMIT 257
                )
            """,
            rows_statement="""
                SELECT CAST(superseded_claim_id AS BLOB) AS superseded_claim_id
                FROM claim_supersessions
                WHERE claim_id = ? ORDER BY superseded_claim_id LIMIT 257
            """,
            parameters=(selector.source_id,),
            path=f"claim {selector.source_id} supersessions",
            max_records=256,
        )
        supersedes = [
            _stored_utf8(item["superseded_claim_id"], "superseded claim ID")
            for item in supersession_rows
        ]
        references = _bounded_subject_references(connection, "claim", selector.source_id)
        object_kind = _stored_utf8(row["object_kind"], "claim object kind")
        object_value = (
            {"entity_id": _stored_utf8(row["object_entity_id"], "claim object entity ID")}
            if object_kind == "entity"
            else {"value": _stored_json_value(row["object_json"], "claim object value")}
        )
        content = _bounded_exact_content(
            {
                "claim_id": _stored_utf8(row["claim_id"], "claim ID"),
                "subject_entity_id": _stored_utf8(
                    row["subject_entity_id"], "claim subject entity ID"
                ),
                "predicate": _stored_utf8(row["predicate"], "claim predicate"),
                "object": object_value,
                "valid_from": _stored_utf8(row["valid_from"], "claim valid_from"),
                "valid_until": (
                    None
                    if row["valid_until"] is None
                    else _stored_utf8(row["valid_until"], "claim valid_until")
                ),
                "confidence": float(row["confidence"]),
                "status": _stored_utf8(row["status"], "claim status"),
                "derived_at": _stored_utf8(row["derived_at"], "claim derived_at"),
                "supersedes_claim_ids": supersedes,
                "evidence_refs": list(references),
            },
            source_ref,
        )
        metadata = SourceMetadata()
        citations = references or (source_ref,)
    if not _metadata_matches(metadata, filters):
        return None
    return ExactRecord(
        source_ref=source_ref,
        source_kind=selector.kind,
        source_id=selector.source_id,
        event_id=selector.event_id,
        content=content,
        citations=citations,
        metadata=metadata,
    )


_FTS_STATE_QUERIES: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "data",
        "SELECT id, CAST(block AS BLOB) AS block FROM lexical_fts_data ORDER BY id",
        """
        SELECT count(*), coalesce(sum(
            length(CAST(id AS BLOB)) + length(CAST(block AS BLOB))
        ), 0)
        FROM (SELECT id, block FROM lexical_fts_data LIMIT ?)
        """,
    ),
    (
        "docsize",
        "SELECT id, CAST(sz AS BLOB) AS sz FROM lexical_fts_docsize ORDER BY id",
        """
        SELECT count(*), coalesce(sum(
            length(CAST(id AS BLOB)) + length(CAST(sz AS BLOB))
        ), 0)
        FROM (SELECT id, sz FROM lexical_fts_docsize LIMIT ?)
        """,
    ),
    (
        "idx",
        """SELECT segid, CAST(term AS BLOB) AS term, pgno
           FROM lexical_fts_idx ORDER BY segid, term""",
        """
        SELECT count(*), coalesce(sum(
            length(CAST(segid AS BLOB)) + length(CAST(term AS BLOB))
            + length(CAST(pgno AS BLOB))
        ), 0)
        FROM (SELECT segid, term, pgno FROM lexical_fts_idx LIMIT ?)
        """,
    ),
    (
        "config",
        """SELECT CAST(k AS BLOB) AS k, CAST(v AS BLOB) AS v
           FROM lexical_fts_config ORDER BY k""",
        """
        SELECT count(*), coalesce(sum(
            length(CAST(k AS BLOB)) + length(CAST(v AS BLOB))
        ), 0)
        FROM (SELECT k, v FROM lexical_fts_config LIMIT ?)
        """,
    ),
)


def _encoded_fts_state_value(value: object) -> bytes:
    if type(value) is int:
        encoded = str(value).encode("ascii")
        tag = b"i"
    elif isinstance(value, bytes):
        encoded = value
        tag = b"b"
    else:
        raise RetrievalStorageError("FTS5 state contains an invalid value type")
    return tag + len(encoded).to_bytes(8, "big") + encoded


def _fts_state_fingerprint(connection: sqlite3.Connection) -> str:
    total_records = 0
    total_bytes = 0
    for _, _, summary_statement in _FTS_STATE_QUERIES:
        remaining_records = MAX_FTS_STATE_RECORDS - total_records
        remaining_bytes = MAX_FTS_STATE_BYTES - total_bytes
        count, byte_count = _bounded_summary(
            connection.execute(summary_statement, (remaining_records + 1,)).fetchone(),
            "FTS5 token state",
            max_records=remaining_records,
            max_bytes=remaining_bytes,
        )
        total_records += count
        total_bytes += byte_count

    digest = hashlib.sha256()
    digest.update(b"praxisledger.fts-state/v1\n")
    for table_name, rows_statement, _ in _FTS_STATE_QUERIES:
        digest.update(table_name.encode("ascii") + b"\n")
        for row in connection.execute(rows_statement):
            digest.update(b"r")
            for value in row:
                digest.update(_encoded_fts_state_value(value))
    return f"sha256:{digest.hexdigest()}"


def _expected_fts_state_fingerprint(entries: Sequence[LexicalIndexEntry]) -> str:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        connection.enable_load_extension(False)
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SQLITE_VALUE_BYTES)
        connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQLITE_SQL_BYTES)
        connection.execute(
            """CREATE VIRTUAL TABLE lexical_fts
               USING fts5(content, content='', tokenize='unicode61 remove_diacritics 0')"""
        )
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany(
            "INSERT INTO lexical_fts(rowid, content) VALUES (?, ?)",
            ((row_id, entry.content) for row_id, entry in enumerate(entries, start=1)),
        )
        connection.execute("COMMIT")
        return _fts_state_fingerprint(connection)
    except RetrievalError:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    except sqlite3.Error as error:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise RetrievalStorageError("could not prepare an FTS5 integrity seal") from error
    finally:
        connection.close()


def _persisted_index_state(
    connection: sqlite3.Connection,
) -> tuple[IndexState, str] | None:
    count, _ = _bounded_summary(
        connection.execute(
            """
            SELECT count(*), coalesce(sum(
                length(CAST(ledger_revision AS BLOB))
                + length(CAST(entry_count AS BLOB))
                + length(CAST(index_fingerprint AS BLOB))
                + length(CAST(fts_state_fingerprint AS BLOB))
            ), 0)
            FROM lexical_index_state WHERE singleton = 1
            """
        ).fetchone(),
        "lexical index state",
        max_records=1,
        max_bytes=512,
    )
    if count == 0:
        return None
    row = connection.execute(
        """SELECT CAST(ledger_revision AS BLOB), entry_count,
                  CAST(index_fingerprint AS BLOB), CAST(fts_state_fingerprint AS BLOB)
           FROM lexical_index_state WHERE singleton = 1"""
    ).fetchone()
    if row is None or type(row[1]) is not int:
        raise RetrievalStorageError("lexical index state changed during bounded read")
    ledger_revision = _stored_utf8(row[0], "lexical index ledger revision")
    index_fingerprint = _stored_utf8(row[2], "lexical index fingerprint")
    fts_state_fingerprint = _stored_utf8(row[3], "FTS5 state fingerprint")
    for value, path in (
        (ledger_revision, "lexical index ledger revision"),
        (index_fingerprint, "lexical index fingerprint"),
        (fts_state_fingerprint, "FTS5 state fingerprint"),
    ):
        if not (
            len(value) == 71
            and value.startswith("sha256:")
            and all(character in "0123456789abcdef" for character in value[7:])
        ):
            raise RetrievalStorageError(f"stored {path} is not a lowercase SHA-256 digest")
    return (
        IndexState(
            ledger_revision=ledger_revision,
            entry_count=row[1],
            index_fingerprint=index_fingerprint,
        ),
        fts_state_fingerprint,
    )


def _index_state(connection: sqlite3.Connection) -> IndexState | None:
    persisted = _persisted_index_state(connection)
    return None if persisted is None else persisted[0]


def _validated_index_state(connection: sqlite3.Connection) -> IndexState | None:
    persisted = _persisted_index_state(connection)
    if persisted is None:
        return None
    state, stored_fts_fingerprint = persisted
    if not 0 <= state.entry_count <= MAX_INDEX_ENTRIES:
        raise RetrievalStorageError("lexical index state has an invalid entry count")
    mapping_count, _ = _bounded_summary(
        connection.execute(
            """
            SELECT count(*), coalesce(sum(
                length(CAST(row_id AS BLOB)) + length(CAST(source_ref AS BLOB))
                + length(CAST(source_kind AS BLOB)) + length(CAST(source_id AS BLOB))
                + coalesce(length(CAST(event_id AS BLOB)), 0)
                + length(CAST(chunk_ordinal AS BLOB))
                + length(CAST(content_digest AS BLOB))
                + coalesce(length(CAST(media_type AS BLOB)), 0)
                + coalesce(length(CAST(event_type AS BLOB)), 0)
                + coalesce(length(CAST(observation_kind AS BLOB)), 0)
            ), 0)
            FROM (SELECT * FROM lexical_sources LIMIT ?)
            """,
            (MAX_INDEX_ENTRIES + 1,),
        ).fetchone(),
        "lexical index mappings",
        max_records=MAX_INDEX_ENTRIES,
        max_bytes=MAX_INDEX_MAPPING_BYTES,
    )
    if mapping_count != state.entry_count:
        raise RetrievalStorageError("lexical index mapping count does not match index state")
    rows = connection.execute(
        """
        SELECT row_id, CAST(source_ref AS BLOB) AS source_ref,
               CAST(source_kind AS BLOB) AS source_kind,
               CAST(source_id AS BLOB) AS source_id,
               CAST(event_id AS BLOB) AS event_id, chunk_ordinal,
               CAST(content_digest AS BLOB) AS content_digest,
               CAST(media_type AS BLOB) AS media_type,
               CAST(event_type AS BLOB) AS event_type,
               CAST(observation_kind AS BLOB) AS observation_kind
        FROM lexical_sources ORDER BY source_ref LIMIT ?
        """,
        (MAX_INDEX_ENTRIES + 1,),
    ).fetchall()
    if len(rows) != mapping_count:
        raise RetrievalStorageError("lexical index mappings changed during bounded read")
    if any(type(row["row_id"]) is not int for row in rows):
        raise RetrievalStorageError("lexical index row IDs are not integers")
    row_ids = sorted(row["row_id"] for row in rows)
    if row_ids != list(range(1, state.entry_count + 1)):
        raise RetrievalStorageError("lexical index row IDs are not contiguous")
    entries = tuple(
        LexicalIndexEntry(source=_lexical_source_from_row(row), content="") for row in rows
    )
    expected_fingerprint = build_index_fingerprint(state.ledger_revision, entries)
    if expected_fingerprint != state.index_fingerprint:
        raise RetrievalStorageError("lexical index fingerprint does not match source mappings")
    fts_count_row = connection.execute("SELECT count(*) FROM lexical_fts").fetchone()
    if fts_count_row is None or int(fts_count_row[0]) != state.entry_count:
        raise RetrievalStorageError("FTS5 row count does not match index state")
    if _fts_state_fingerprint(connection) != stored_fts_fingerprint:
        raise RetrievalStorageError("FTS5 token state fingerprint does not match index state")
    return state


def _lexical_source_from_row(row: sqlite3.Row) -> LexicalSource:
    source_kind = _stored_utf8(row["source_kind"], "lexical source kind")
    source_id = _stored_utf8(row["source_id"], "lexical source ID")
    event_id = (
        None
        if row["event_id"] is None
        else _stored_utf8(row["event_id"], "lexical source event ID")
    )
    if type(row["chunk_ordinal"]) is not int or row["chunk_ordinal"] < 0:
        raise RetrievalStorageError("lexical source has an invalid chunk ordinal")
    ordinal = row["chunk_ordinal"]
    source_ref = _stored_utf8(row["source_ref"], "lexical source reference")
    media_type = (
        None
        if row["media_type"] is None
        else _stored_utf8(row["media_type"], "lexical source media type")
    )
    event_type = (
        None
        if row["event_type"] is None
        else _stored_utf8(row["event_type"], "lexical source event type")
    )
    observation_kind = (
        None
        if row["observation_kind"] is None
        else _stored_utf8(row["observation_kind"], "lexical source observation kind")
    )
    if source_kind == "artifact" and event_id is None and media_type is not None:
        expected_ref = f"artifact:{source_id}#chunk={ordinal}"
        identity_valid = (
            len(source_id) == 71
            and source_id.startswith("sha256:")
            and all(character in "0123456789abcdef" for character in source_id[7:])
            and event_type is None
            and observation_kind is None
        )
    elif (
        source_kind == "observation"
        and event_id is not None
        and media_type is None
        and event_type is not None
        and observation_kind is not None
    ):
        expected_ref = f"observation:{event_id}:{source_id}#chunk={ordinal}"
        identity_valid = (
            event_id.startswith("evt_")
            and len(event_id) <= 132
            and source_id.startswith("obs_")
            and len(source_id) <= 132
        )
    else:
        raise RetrievalStorageError("lexical source has an invalid source identity")
    digest = _stored_utf8(row["content_digest"], "lexical source content digest")
    if (
        not identity_valid
        or source_ref != expected_ref
        or not (
            len(digest) == 71
            and digest.startswith("sha256:")
            and all(character in "0123456789abcdef" for character in digest[7:])
        )
    ):
        raise RetrievalStorageError("lexical source mapping is not canonical")
    return LexicalSource(
        source_ref=source_ref,
        source_kind=source_kind,
        source_id=source_id,
        event_id=event_id,
        chunk_ordinal=ordinal,
        content_digest=digest,
        metadata=SourceMetadata(
            media_type=media_type,
            event_type=event_type,
            observation_kind=observation_kind,
        ),
    )


def _lexical_matches(
    connection: sqlite3.Connection,
    compiled_query: str,
    filters: RetrievalFilters,
    limit: int,
) -> tuple[LexicalMatch, ...]:
    conditions = ["lexical_fts MATCH ?"]
    parameters: list[object] = [compiled_query]
    for column, values in (
        ("event_type", filters.event_types),
        ("observation_kind", filters.observation_kinds),
        ("media_type", filters.media_types),
    ):
        if values:
            placeholders = ",".join("?" for _ in values)
            conditions.append(f"lexical_sources.{column} IN ({placeholders})")
            parameters.extend(values)
    parameters.append(limit)
    statement = f"""
        SELECT CAST(lexical_sources.source_ref AS BLOB) AS source_ref,
               CAST(lexical_sources.source_kind AS BLOB) AS source_kind,
               CAST(lexical_sources.source_id AS BLOB) AS source_id,
               CAST(lexical_sources.event_id AS BLOB) AS event_id,
               lexical_sources.chunk_ordinal,
               CAST(lexical_sources.content_digest AS BLOB) AS content_digest,
               CAST(lexical_sources.media_type AS BLOB) AS media_type,
               CAST(lexical_sources.event_type AS BLOB) AS event_type,
               CAST(lexical_sources.observation_kind AS BLOB) AS observation_kind,
               bm25(lexical_fts) AS score
        FROM lexical_fts
        JOIN lexical_sources ON lexical_sources.row_id = lexical_fts.rowid
        WHERE {" AND ".join(conditions)}
        ORDER BY score,
                 lexical_sources.source_kind,
                 coalesce(lexical_sources.event_id, ''),
                 lexical_sources.source_id,
                 lexical_sources.chunk_ordinal,
                 lexical_sources.source_ref
        LIMIT ?
    """
    progress_calls = 0

    def interrupt_expensive_search() -> int:
        nonlocal progress_calls
        progress_calls += 1
        return int(progress_calls > MAX_FTS_PROGRESS_CALLBACKS)

    connection.set_progress_handler(interrupt_expensive_search, FTS_PROGRESS_INTERVAL)
    try:
        rows = connection.execute(statement, parameters).fetchall()
    except sqlite3.OperationalError as error:
        if "interrupt" in str(error).lower():
            raise RetrievalResourceLimitError(
                "lexical search exceeded the SQLite instruction budget"
            ) from error
        raise RetrievalStorageError("lexical search failed") from error
    finally:
        connection.set_progress_handler(None, 0)
    return tuple(
        LexicalMatch(source=_lexical_source_from_row(row), fts5_bm25=float(row["score"]))
        for row in rows
    )


def _graph_text(value: object, path: str, *, maximum: int = MAX_JSON_DOCUMENT_BYTES) -> str:
    if not isinstance(value, bytes) or len(value) > maximum:
        raise GraphStorageError(f"stored {path} is not bounded byte text")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GraphStorageError(f"stored {path} is not valid UTF-8") from error


def _graph_json_object(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, bytes):
        raise GraphStorageError(f"stored {path} is not bounded JSON bytes")
    try:
        return cast(dict[str, object], parse_json_document(value, source=f"stored {path}"))
    except IngestionError as error:
        raise GraphStorageError(f"stored {path} is not bounded canonical JSON") from error


def _graph_bounded_summary(
    row: sqlite3.Row | tuple[object, ...] | None,
    path: str,
    *,
    max_records: int,
    max_bytes: int,
) -> tuple[int, int]:
    if row is None or len(row) != 2 or type(row[0]) is not int or type(row[1]) is not int:
        raise GraphStorageError(f"stored {path} has an invalid size summary")
    record_count = row[0]
    byte_count = row[1]
    if record_count < 0 or byte_count < 0:
        raise GraphStorageError(f"stored {path} has a negative size summary")
    if record_count > max_records:
        raise GraphResourceLimitError(f"stored {path} has more than {max_records} records")
    if byte_count > max_bytes:
        raise GraphResourceLimitError(f"stored {path} exceeds {max_bytes} aggregate bytes")
    return record_count, byte_count


def _graph_projection_state(connection: sqlite3.Connection) -> GraphProjectionState | None:
    count, _ = _graph_bounded_summary(
        connection.execute(
            """
            SELECT count(*), coalesce(sum(
                length(CAST(ledger_revision AS BLOB))
                + length(CAST(policy_id AS BLOB))
                + length(CAST(policy_fingerprint AS BLOB))
                + length(CAST(graph_fingerprint AS BLOB))
            ), 0)
            FROM (
                SELECT snapshot.ledger_revision, snapshot.policy_id,
                       snapshot.policy_fingerprint, snapshot.graph_fingerprint
                FROM graph_projection_state AS state
                JOIN graph_snapshots AS snapshot
                  ON snapshot.graph_fingerprint = state.graph_fingerprint
                WHERE state.singleton = 1
                LIMIT 2
            )
            """
        ).fetchone(),
        "graph projection state",
        max_records=1,
        max_bytes=512,
    )
    if count == 0:
        return None
    row = connection.execute(
        """
        SELECT CAST(snapshot.ledger_revision AS BLOB) AS ledger_revision,
               CAST(snapshot.policy_id AS BLOB) AS policy_id,
               CAST(snapshot.policy_fingerprint AS BLOB) AS policy_fingerprint,
               CAST(snapshot.graph_fingerprint AS BLOB) AS graph_fingerprint
        FROM graph_projection_state AS state
        JOIN graph_snapshots AS snapshot
          ON snapshot.graph_fingerprint = state.graph_fingerprint
        WHERE state.singleton = 1
        """
    ).fetchone()
    if row is None:
        raise GraphStorageError("graph projection state changed during bounded read")
    return GraphProjectionState(
        ledger_revision=_graph_text(row["ledger_revision"], "graph ledger revision", maximum=71),
        policy_id=_graph_text(row["policy_id"], "graph policy ID", maximum=135),
        policy_fingerprint=_graph_text(
            row["policy_fingerprint"], "graph policy fingerprint", maximum=71
        ),
        graph_fingerprint=_graph_text(row["graph_fingerprint"], "graph fingerprint", maximum=71),
    )


type _ProjectedTable = Literal[
    "projected_entities", "projected_edges", "projected_claims", "projected_claim_conflicts"
]

_GRAPH_TABLE_COLUMNS: Final[dict[_ProjectedTable, tuple[str, ...]]] = {
    "projected_entities": ("entity_id", "record_json"),
    "projected_edges": (
        "edge_id",
        "source_entity_id",
        "target_entity_id",
        "relation_type",
        "record_json",
    ),
    "projected_claims": ("claim_id", "subject_entity_id", "predicate", "record_json"),
    "projected_claim_conflicts": (
        "ordinal",
        "left_claim_id",
        "right_claim_id",
        "record_json",
    ),
}


def _graph_table_summary(
    connection: sqlite3.Connection,
    table: _ProjectedTable,
    graph_fingerprint: str,
    maximum: int,
) -> tuple[int, int, int]:
    selected_columns = ", ".join(_GRAPH_TABLE_COLUMNS[table])
    fetched_byte_expression = " + ".join(
        f"coalesce(length(CAST({column} AS BLOB)), 0)" for column in _GRAPH_TABLE_COLUMNS[table]
    )
    row = connection.execute(
        f"""
        SELECT count(*),
               coalesce(sum(length(CAST(record_json AS BLOB))), 0),
               coalesce(sum({fetched_byte_expression}), 0)
        FROM (
            SELECT {selected_columns} FROM {table}
            WHERE graph_fingerprint = ? LIMIT ?
        )
        """,
        (graph_fingerprint, maximum + 1),
    ).fetchone()
    if (
        row is None
        or len(row) != 3
        or type(row[0]) is not int
        or type(row[1]) is not int
        or type(row[2]) is not int
        or row[0] < 0
        or row[1] < 0
        or row[2] < row[1]
    ):
        raise GraphStorageError(f"stored {table} has an invalid size summary")
    if row[0] > maximum:
        raise GraphResourceLimitError(f"stored {table} has more than {maximum} records")
    return row[0], row[1], row[2]


def _graph_metadata_summary(
    connection: sqlite3.Connection, graph_fingerprint: str
) -> tuple[int, int, int]:
    row = connection.execute(
        """
        SELECT count(*),
               coalesce(sum(length(CAST(policy_json AS BLOB))), 0),
               coalesce(sum(
                   length(CAST(ledger_revision AS BLOB))
                   + length(CAST(policy_id AS BLOB))
                   + length(CAST(policy_fingerprint AS BLOB))
                   + length(CAST(policy_json AS BLOB))
                   + length(CAST(entity_count AS BLOB))
                   + length(CAST(edge_count AS BLOB))
                   + length(CAST(claim_count AS BLOB))
                   + length(CAST(conflict_count AS BLOB))
               ), 0)
        FROM (
            SELECT ledger_revision, policy_id, policy_fingerprint, policy_json,
                   entity_count, edge_count, claim_count, conflict_count
            FROM graph_snapshots WHERE graph_fingerprint = ? LIMIT 2
        )
        """,
        (graph_fingerprint,),
    ).fetchone()
    if (
        row is None
        or len(row) != 3
        or type(row[0]) is not int
        or type(row[1]) is not int
        or type(row[2]) is not int
        or row[0] < 0
        or row[1] < 0
        or row[2] < row[1]
    ):
        raise GraphStorageError("stored graph metadata has an invalid size summary")
    if row[0] > 1:
        raise GraphStorageError("stored graph fingerprint is not unique")
    if row[1] > MAX_GRAPH_SNAPSHOT_BYTES:
        raise GraphResourceLimitError(
            f"stored graph snapshot exceeds {MAX_GRAPH_SNAPSHOT_BYTES} bytes"
        )
    if row[2] - row[1] > 1_024:
        raise GraphResourceLimitError("stored graph metadata exceeds 1024 index bytes")
    return row[0], row[1], row[2]


def _stored_graph_snapshot(connection: sqlite3.Connection, graph_fingerprint: str) -> GraphSnapshot:
    metadata_count, policy_byte_count, _ = _graph_metadata_summary(connection, graph_fingerprint)
    if metadata_count == 0:
        raise StaleGraphError(f"graph snapshot does not exist: {graph_fingerprint}")
    metadata = connection.execute(
        """
        SELECT CAST(ledger_revision AS BLOB) AS ledger_revision,
               CAST(policy_id AS BLOB) AS policy_id,
               CAST(policy_fingerprint AS BLOB) AS policy_fingerprint,
               CAST(policy_json AS BLOB) AS policy_json,
               entity_count, edge_count, claim_count, conflict_count
        FROM graph_snapshots WHERE graph_fingerprint = ?
        """,
        (graph_fingerprint,),
    ).fetchone()
    if metadata is None:
        raise GraphStorageError("graph metadata changed during bounded read")
    counts: list[int] = []
    for name in ("entity_count", "edge_count", "claim_count", "conflict_count"):
        value = metadata[name]
        if type(value) is not int or value < 0:
            raise GraphStorageError(f"stored graph {name} is invalid")
        counts.append(value)
    maxima = (
        MAX_PROJECTED_ENTITIES,
        MAX_PROJECTED_EDGES,
        MAX_PROJECTED_CLAIMS,
        MAX_PROJECTED_CONFLICTS,
    )
    if any(count > maximum for count, maximum in zip(counts, maxima, strict=True)):
        raise GraphResourceLimitError("stored graph snapshot count exceeds a hard limit")
    if sum(counts) > MAX_PROJECTED_RECORDS:
        raise GraphResourceLimitError("stored graph snapshot has too many records")

    tables: tuple[_ProjectedTable, ...] = (
        "projected_entities",
        "projected_edges",
        "projected_claims",
        "projected_claim_conflicts",
    )
    summaries = tuple(
        _graph_table_summary(connection, table, graph_fingerprint, maximum)
        for table, maximum in zip(tables, maxima, strict=True)
    )
    if tuple(count for count, _, _ in summaries) != tuple(counts):
        raise GraphStorageError("stored graph snapshot counts do not match projected rows")
    policy_bytes = metadata["policy_json"]
    if not isinstance(policy_bytes, bytes):
        raise GraphStorageError("stored graph policy is not bounded JSON bytes")
    if len(policy_bytes) != policy_byte_count:
        raise GraphStorageError("stored graph policy changed during bounded read")
    if policy_byte_count + sum(document_size for _, document_size, _ in summaries) > (
        MAX_GRAPH_SNAPSHOT_BYTES
    ):
        raise GraphResourceLimitError(
            f"stored graph snapshot exceeds {MAX_GRAPH_SNAPSHOT_BYTES} bytes"
        )
    duplicated_index_bytes = sum(
        fetched_size - document_size for _, document_size, fetched_size in summaries
    )
    if duplicated_index_bytes > MAX_GRAPH_SNAPSHOT_BYTES:
        raise GraphResourceLimitError(
            f"stored graph index columns exceed {MAX_GRAPH_SNAPSHOT_BYTES} bytes"
        )

    entity_rows = connection.execute(
        """
        SELECT CAST(entity_id AS BLOB) AS entity_id, CAST(record_json AS BLOB) AS record_json
        FROM projected_entities WHERE graph_fingerprint = ? ORDER BY entity_id
        """,
        (graph_fingerprint,),
    ).fetchall()
    edge_rows = connection.execute(
        """
        SELECT CAST(edge_id AS BLOB) AS edge_id,
               CAST(source_entity_id AS BLOB) AS source_entity_id,
               CAST(target_entity_id AS BLOB) AS target_entity_id,
               CAST(relation_type AS BLOB) AS relation_type,
               CAST(record_json AS BLOB) AS record_json
        FROM projected_edges WHERE graph_fingerprint = ? ORDER BY edge_id
        """,
        (graph_fingerprint,),
    ).fetchall()
    claim_rows = connection.execute(
        """
        SELECT CAST(claim_id AS BLOB) AS claim_id,
               CAST(subject_entity_id AS BLOB) AS subject_entity_id,
               CAST(predicate AS BLOB) AS predicate,
               CAST(record_json AS BLOB) AS record_json
        FROM projected_claims WHERE graph_fingerprint = ? ORDER BY claim_id
        """,
        (graph_fingerprint,),
    ).fetchall()
    conflict_rows = connection.execute(
        """
        SELECT ordinal, CAST(left_claim_id AS BLOB) AS left_claim_id,
               CAST(right_claim_id AS BLOB) AS right_claim_id,
               CAST(record_json AS BLOB) AS record_json
        FROM projected_claim_conflicts WHERE graph_fingerprint = ? ORDER BY ordinal
        """,
        (graph_fingerprint,),
    ).fetchall()
    result = restore_graph_snapshot(
        ledger_revision=_graph_text(
            metadata["ledger_revision"], "graph ledger revision", maximum=71
        ),
        policy_document=_graph_json_object(policy_bytes, "graph policy"),
        entity_documents=tuple(
            _graph_json_object(row["record_json"], "projected entity") for row in entity_rows
        ),
        edge_documents=tuple(
            _graph_json_object(row["record_json"], "projected edge") for row in edge_rows
        ),
        claim_documents=tuple(
            _graph_json_object(row["record_json"], "projected claim") for row in claim_rows
        ),
        conflict_documents=tuple(
            _graph_json_object(row["record_json"], "projected conflict") for row in conflict_rows
        ),
    )
    if result.policy.policy_id != _graph_text(
        metadata["policy_id"], "graph policy ID", maximum=135
    ):
        raise GraphStorageError("stored graph policy ID does not match its document")
    if result.policy.policy_fingerprint != _graph_text(
        metadata["policy_fingerprint"], "graph policy fingerprint", maximum=71
    ):
        raise GraphStorageError("stored graph policy fingerprint does not match its document")
    if result.graph_fingerprint != graph_fingerprint:
        raise GraphStorageError("stored graph fingerprint does not match projected rows")
    for row, entity in zip(entity_rows, result.entities, strict=True):
        if _graph_text(row["entity_id"], "projected entity ID", maximum=132) != entity.entity_id:
            raise GraphStorageError("projected entity identity does not match its document")
    for row, edge in zip(edge_rows, result.edges, strict=True):
        extracted = (
            _graph_text(row["edge_id"], "projected edge ID", maximum=133),
            _graph_text(row["source_entity_id"], "projected edge source", maximum=132),
            _graph_text(row["target_entity_id"], "projected edge target", maximum=132),
            _graph_text(row["relation_type"], "projected edge relation", maximum=128),
        )
        if extracted != (
            edge.edge_id,
            edge.source_entity_id,
            edge.target_entity_id,
            edge.relation_type,
        ):
            raise GraphStorageError("projected edge columns do not match its document")
    for row, claim in zip(claim_rows, result.claims, strict=True):
        extracted = (
            _graph_text(row["claim_id"], "projected claim ID", maximum=134),
            _graph_text(row["subject_entity_id"], "projected claim subject", maximum=132),
            _graph_text(row["predicate"], "projected claim predicate", maximum=128),
        )
        if extracted != (claim.claim_id, claim.subject_entity_id, claim.predicate):
            raise GraphStorageError("projected claim columns do not match its document")
    for ordinal, (row, conflict) in enumerate(zip(conflict_rows, result.conflicts, strict=True)):
        extracted = (
            row["ordinal"],
            _graph_text(row["left_claim_id"], "left conflict claim", maximum=134),
            _graph_text(row["right_claim_id"], "right conflict claim", maximum=134),
        )
        if extracted != (ordinal, conflict.left_claim_id, conflict.right_claim_id):
            raise GraphStorageError("projected conflict columns do not match its document")
    return result


class SQLiteLedgerRepository:
    """SQLite implementation of the typed ledger repository port."""

    def __init__(self, path: Path, connection: sqlite3.Connection) -> None:
        self._path = path
        self._connection = connection
        self._write_lock = threading.RLock()
        self._closed = False

    @classmethod
    def open(
        cls,
        path: str | Path,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    ) -> SQLiteLedgerRepository:
        """Open, configure, and atomically migrate one local SQLite store."""

        timeout_ms = _validate_busy_timeout(busy_timeout_ms)
        database_path = _validate_database_path(Path(path))
        fresh_initialization = _claim_fresh_database_initialization(database_path)
        try:
            if not fresh_initialization:
                _preflight_existing_database(database_path, timeout_ms)
            try:
                connection = sqlite3.connect(
                    database_path,
                    timeout=timeout_ms / 1_000,
                    isolation_level=None,
                    check_same_thread=False,
                )
            except sqlite3.Error as error:
                raise MigrationError("SQLite database could not be opened for migration") from error
            try:
                connection.row_factory = sqlite3.Row
                _configure_connection(connection, timeout_ms)
                _ensure_migration_table(connection)
                _validate_installed_schema(connection)
                _apply_migrations(connection)
                _validate_installed_schema(connection)
            except BaseException as error:
                connection.close()
                if not isinstance(error, Exception):
                    raise
                if isinstance(error, (IntegrityCheckError, MigrationError)):
                    raise
                if isinstance(error, sqlite3.Error):
                    raise MigrationError("SQLite database migration failed") from error
                raise
            if fresh_initialization:
                database_path.chmod(0o600)
            return cls(database_path, connection)
        finally:
            if fresh_initialization:
                _finish_fresh_database_initialization(database_path)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def schema_version(self) -> int:
        self._require_open()
        versions = _applied_versions(self._connection)
        return versions[-1] if versions else 0

    def settings(self) -> LedgerSettings:
        self._require_open()
        return LedgerSettings(
            journal_mode=str(_read_pragma(self._connection, "journal_mode")).lower(),
            foreign_keys=bool(_read_pragma(self._connection, "foreign_keys")),
            trusted_schema=bool(_read_pragma(self._connection, "trusted_schema")),
            mmap_size=_read_int_pragma(self._connection, "mmap_size"),
            busy_timeout_ms=_read_int_pragma(self._connection, "busy_timeout"),
            defensive=bool(self._connection.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE)),
            load_extension_enabled=bool(
                self._connection.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION)
            ),
        )

    def schema_fingerprint(self) -> str:
        self._require_open()
        return _schema_fingerprint(self._connection)

    def integrity_check(self) -> tuple[str, ...]:
        with self._write_lock:
            self._require_open()
            return _integrity_diagnostics(self._connection)

    def ledger_revision(self) -> str:
        """Return the deterministic fingerprint of current logical ledger state."""

        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                if not self._connection.in_transaction:
                    self._connection.execute("BEGIN")
                    transaction_started = True
                revision = _ledger_revision(self._connection)
                if transaction_started:
                    self._connection.execute("COMMIT")
                    transaction_started = False
                return revision
            except BaseException:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                raise

    def evidence_snapshot(self) -> EvidenceSnapshot:
        """Read bounded canonical artifact and event records at one revision."""

        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN")
                transaction_started = True
                revision = _ledger_revision(self._connection)
                artifact_summary = self._connection.execute(
                    "SELECT count(*), coalesce(max(length(CAST(digest AS BLOB))), 0) FROM artifacts"
                ).fetchone()
                event_summary = self._connection.execute(
                    "SELECT count(*), coalesce(max(length(CAST(event_id AS BLOB))), 0) "
                    "FROM evidence_events"
                ).fetchone()
                if artifact_summary is None or event_summary is None:
                    raise RetrievalStorageError("could not count canonical records")
                if int(artifact_summary[1]) > 71 or int(event_summary[1]) > 132:
                    raise RetrievalStorageError("canonical record identity exceeds its bound")
                artifact_ids = [
                    str(row[0])
                    for row in self._connection.execute(
                        "SELECT digest FROM artifacts ORDER BY digest"
                    ).fetchall()
                ]
                event_ids = [
                    str(row[0])
                    for row in self._connection.execute(
                        "SELECT event_id FROM evidence_events ORDER BY event_id"
                    ).fetchall()
                ]
                artifacts = tuple(
                    artifact
                    for digest in artifact_ids
                    if (artifact := _select_artifact(self._connection, digest)) is not None
                )
                events = tuple(
                    event
                    for event_id in event_ids
                    if (event := _select_event(self._connection, event_id)) is not None
                )
                if len(artifacts) != len(artifact_ids) or len(events) != len(event_ids):
                    raise RetrievalStorageError("canonical records changed during snapshot")
                self._connection.execute("COMMIT")
                transaction_started = False
                return EvidenceSnapshot(
                    ledger_revision=revision,
                    artifacts=artifacts,
                    events=events,
                )
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, RetrievalError):
                    raise
                if isinstance(error, IngestionError):
                    raise RetrievalStorageError(
                        "canonical evidence snapshot contains invalid stored data"
                    ) from error
                raise RetrievalStorageError(
                    "could not read a canonical evidence snapshot"
                ) from error

    def graph_projection_state(self) -> GraphProjectionState | None:
        """Return current derived graph identity without claiming freshness."""

        with self._write_lock:
            self._require_open()
            return _graph_projection_state(self._connection)

    def replace_graph_snapshot(self, snapshot: GraphSnapshot) -> GraphProjectionReceipt:
        """Atomically replace derived temporal-graph state for an unchanged ledger."""

        if not isinstance(snapshot, GraphSnapshot):
            raise TypeError("snapshot must be a GraphSnapshot")
        if snapshot.entities != tuple(sorted(snapshot.entities, key=lambda item: item.entity_id)):
            raise GraphStorageError("projected entities must be in stable identity order")
        if snapshot.edges != tuple(sorted(snapshot.edges, key=lambda item: item.edge_id)):
            raise GraphStorageError("projected edges must be in stable identity order")
        if snapshot.claims != tuple(sorted(snapshot.claims, key=lambda item: item.claim_id)):
            raise GraphStorageError("projected claims must be in stable identity order")
        if snapshot.conflicts != tuple(sorted(snapshot.conflicts)):
            raise GraphStorageError("projected conflicts must be in stable identity order")
        graph_fingerprint = snapshot.graph_fingerprint
        policy_json = canonical_json(snapshot.policy.as_dict())
        entity_rows = tuple(
            (graph_fingerprint, entity.entity_id, canonical_json(entity.as_dict()))
            for entity in snapshot.entities
        )
        edge_rows = tuple(
            (
                graph_fingerprint,
                edge.edge_id,
                edge.source_entity_id,
                edge.target_entity_id,
                edge.relation_type,
                canonical_json(edge.as_dict()),
            )
            for edge in snapshot.edges
        )
        claim_rows = tuple(
            (
                graph_fingerprint,
                claim.claim_id,
                claim.subject_entity_id,
                claim.predicate,
                canonical_json(claim.as_dict()),
            )
            for claim in snapshot.claims
        )
        conflict_rows = tuple(
            (
                graph_fingerprint,
                ordinal,
                conflict.left_claim_id,
                conflict.right_claim_id,
                canonical_json(conflict.as_dict()),
            )
            for ordinal, conflict in enumerate(snapshot.conflicts)
        )
        encoded_size = len(policy_json.encode("utf-8")) + sum(
            len(row[-1].encode("utf-8"))
            for rows in (entity_rows, edge_rows, claim_rows, conflict_rows)
            for row in rows
        )
        if encoded_size > MAX_GRAPH_SNAPSHOT_BYTES:
            raise GraphResourceLimitError(
                f"graph snapshot exceeds {MAX_GRAPH_SNAPSHOT_BYTES} stored bytes"
            )
        receipt = GraphProjectionReceipt(
            ledger_revision=snapshot.ledger_revision,
            policy_id=snapshot.policy.policy_id,
            policy_fingerprint=snapshot.policy.policy_fingerprint,
            graph_fingerprint=graph_fingerprint,
            entity_count=len(snapshot.entities),
            edge_count=len(snapshot.edges),
            claim_count=len(snapshot.claims),
            conflict_count=len(snapshot.conflicts),
        )
        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                transaction_started = True
                if _ledger_revision(self._connection) != snapshot.ledger_revision:
                    raise GraphRevisionMismatchError(
                        "ledger changed while the temporal graph was being prepared"
                    )
                exists = self._connection.execute(
                    "SELECT 1 FROM graph_snapshots WHERE graph_fingerprint = ?",
                    (graph_fingerprint,),
                ).fetchone()
                if exists is None:
                    self._connection.execute(
                        """
                        INSERT INTO graph_snapshots(
                            graph_fingerprint, ledger_revision, policy_id, policy_fingerprint,
                            policy_json, entity_count, edge_count, claim_count, conflict_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            graph_fingerprint,
                            snapshot.ledger_revision,
                            snapshot.policy.policy_id,
                            snapshot.policy.policy_fingerprint,
                            policy_json,
                            len(snapshot.entities),
                            len(snapshot.edges),
                            len(snapshot.claims),
                            len(snapshot.conflicts),
                        ),
                    )
                    self._connection.executemany(
                        "INSERT INTO projected_entities(graph_fingerprint, entity_id, record_json) "
                        "VALUES (?, ?, ?)",
                        entity_rows,
                    )
                    self._connection.executemany(
                        """
                        INSERT INTO projected_edges(
                            graph_fingerprint, edge_id, source_entity_id, target_entity_id,
                            relation_type, record_json
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        edge_rows,
                    )
                    self._connection.executemany(
                        """
                        INSERT INTO projected_claims(
                            graph_fingerprint, claim_id, subject_entity_id, predicate, record_json
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        claim_rows,
                    )
                    self._connection.executemany(
                        """
                        INSERT INTO projected_claim_conflicts(
                            graph_fingerprint, ordinal, left_claim_id, right_claim_id, record_json
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        conflict_rows,
                    )
                persisted = _stored_graph_snapshot(self._connection, graph_fingerprint)
                if persisted != snapshot:
                    raise GraphStorageError("persisted graph snapshot differs from prepared state")
                self._connection.execute(
                    """
                    INSERT INTO graph_projection_state(singleton, graph_fingerprint)
                    VALUES (1, ?)
                    ON CONFLICT(singleton) DO UPDATE SET
                        graph_fingerprint = excluded.graph_fingerprint
                    """,
                    (graph_fingerprint,),
                )
                self._connection.execute(
                    "DELETE FROM graph_snapshots WHERE graph_fingerprint <> ?",
                    (graph_fingerprint,),
                )
                self._connection.execute("COMMIT")
                transaction_started = False
                return receipt
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, GraphError):
                    raise
                if isinstance(error, RetrievalResourceLimitError):
                    raise GraphResourceLimitError(str(error)) from error
                if isinstance(error, RetrievalError):
                    raise GraphStorageError(
                        "could not fingerprint canonical graph evidence"
                    ) from error
                raise GraphStorageError("could not atomically rebuild temporal graph") from error

    def graph_snapshot(self, graph_fingerprint: str) -> GraphSnapshot:
        """Read and authenticate the current fresh graph snapshot in one transaction."""

        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN")
                transaction_started = True
                state = _graph_projection_state(self._connection)
                if state is None:
                    raise StaleGraphError("temporal graph has not been built for this ledger")
                if graph_fingerprint != state.graph_fingerprint:
                    raise StaleGraphError(
                        f"requested graph {graph_fingerprint} is not current "
                        f"{state.graph_fingerprint}"
                    )
                revision = _ledger_revision(self._connection)
                if revision != state.ledger_revision:
                    raise StaleGraphError(
                        f"temporal graph covers {state.ledger_revision}, "
                        f"current ledger is {revision}"
                    )
                snapshot = _stored_graph_snapshot(self._connection, graph_fingerprint)
                self._connection.execute("COMMIT")
                transaction_started = False
                return snapshot
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, GraphError):
                    raise
                if isinstance(error, RetrievalResourceLimitError):
                    raise GraphResourceLimitError(str(error)) from error
                if isinstance(error, RetrievalError):
                    raise GraphStorageError(
                        "could not fingerprint canonical graph evidence"
                    ) from error
                raise GraphStorageError("could not read temporal graph snapshot") from error

    def persist_reason_result(self, result: ReasonResult) -> tuple[ReasonResult, bool]:
        """Immutably store one authenticated reasoning capsule in a single transaction."""

        authenticated = replay_reason_result(result)
        encoded = reasoning_canonical_json(authenticated.as_dict()).encode("utf-8")
        if len(encoded) > MAX_REASON_RESULT_BYTES:
            raise ReasoningStorageError(
                f"reason result exceeds {MAX_REASON_RESULT_BYTES} stored UTF-8 bytes"
            )
        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                transaction_started = True
                revision = _ledger_revision(self._connection)
                if revision != authenticated.ledger_revision:
                    raise ReasoningRevisionMismatchError(
                        f"reason execution covers {authenticated.ledger_revision}, "
                        f"current ledger is {revision}"
                    )
                for evidence in authenticated.selected_evidence:
                    row = self._connection.execute(
                        "SELECT 1 FROM observations WHERE event_id = ? AND observation_id = ?",
                        (evidence.event_id, evidence.observation_id),
                    ).fetchone()
                    if row is None:
                        raise ReasoningStorageError(
                            "selected reasoning evidence no longer resolves: "
                            f"{evidence.event_id}/{evidence.observation_id}"
                        )
                    if evidence.artifact_digest is not None:
                        artifact = self._connection.execute(
                            "SELECT 1 FROM artifacts WHERE digest = ?",
                            (evidence.artifact_digest,),
                        ).fetchone()
                        if artifact is None:
                            raise ReasoningStorageError(
                                "selected reasoning artifact no longer resolves: "
                                f"{evidence.artifact_digest}"
                            )
                existing = self._connection.execute(
                    "SELECT CAST(result_json AS BLOB) FROM reasoning_executions "
                    "WHERE execution_id = ?",
                    (authenticated.execution_id,),
                ).fetchone()
                if existing is not None:
                    stored_bytes = bytes(existing[0])
                    stored = parse_reason_result_bytes(stored_bytes)
                    if stored_bytes != encoded or stored != authenticated:
                        raise ReasoningExecutionConflictError(
                            f"execution {authenticated.execution_id} already has different content"
                        )
                    self._connection.execute("COMMIT")
                    transaction_started = False
                    return stored, False
                self._connection.execute(
                    """
                    INSERT INTO reasoning_executions(
                        execution_id, query_id, ledger_revision,
                        result_fingerprint, result_json
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        authenticated.execution_id,
                        authenticated.request.query.query_id,
                        authenticated.ledger_revision,
                        authenticated.result_fingerprint,
                        encoded.decode("utf-8"),
                    ),
                )
                readback = self._connection.execute(
                    "SELECT CAST(result_json AS BLOB) FROM reasoning_executions "
                    "WHERE execution_id = ?",
                    (authenticated.execution_id,),
                ).fetchone()
                if readback is None or bytes(readback[0]) != encoded:
                    raise ReasoningStorageError(
                        "persisted reason execution differs from prepared bytes"
                    )
                persisted = parse_reason_result_bytes(bytes(readback[0]))
                if persisted != authenticated:
                    raise ReasoningStorageError(
                        "persisted reason execution differs from prepared state"
                    )
                self._connection.execute("COMMIT")
                transaction_started = False
                return persisted, True
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, ReasoningError):
                    raise
                raise ReasoningStorageError(
                    "could not atomically persist reason execution"
                ) from error

    def reasoning_result(self, execution_id: str) -> ReasonResult | None:
        """Read and authenticate one immutable reasoning capsule by exact identity."""

        if not (
            isinstance(execution_id, str)
            and len(execution_id) == 37
            and execution_id.startswith("exec_")
            and all(character in "0123456789abcdef" for character in execution_id[5:])
        ):
            raise ReasoningStorageError("execution_id must be exec_ followed by 32 lowercase hex")
        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN")
                transaction_started = True
                summary = self._connection.execute(
                    """
                    SELECT count(*), coalesce(sum(
                        length(CAST(execution_id AS BLOB))
                        + length(CAST(query_id AS BLOB))
                        + length(CAST(ledger_revision AS BLOB))
                        + length(CAST(result_fingerprint AS BLOB))
                        + length(CAST(result_json AS BLOB))
                    ), 0)
                    FROM reasoning_executions WHERE execution_id = ?
                    """,
                    (execution_id,),
                ).fetchone()
                if summary is None:
                    raise ReasoningStorageError("could not summarize reasoning execution")
                count, byte_count = int(summary[0]), int(summary[1])
                if count == 0:
                    self._connection.execute("COMMIT")
                    transaction_started = False
                    return None
                if count != 1 or byte_count > MAX_REASON_RESULT_BYTES + 512:
                    raise ReasoningStorageError("stored reasoning execution exceeds its bound")
                row = self._connection.execute(
                    """
                    SELECT CAST(execution_id AS BLOB), CAST(query_id AS BLOB),
                           CAST(ledger_revision AS BLOB),
                           CAST(result_fingerprint AS BLOB), CAST(result_json AS BLOB)
                    FROM reasoning_executions WHERE execution_id = ?
                    """,
                    (execution_id,),
                ).fetchone()
                if row is None:
                    raise ReasoningStorageError("reasoning execution changed during bounded read")
                result = parse_reason_result_bytes(bytes(row[4]))
                stored_identity = _stored_utf8(row[0], "reasoning execution ID")
                stored_query = _stored_utf8(row[1], "reasoning query ID")
                stored_revision = _stored_utf8(row[2], "reasoning ledger revision")
                stored_fingerprint = _stored_utf8(row[3], "reasoning result fingerprint")
                if (
                    stored_identity != result.execution_id
                    or stored_query != result.request.query.query_id
                    or stored_revision != result.ledger_revision
                    or stored_fingerprint != result.result_fingerprint
                ):
                    raise ReasoningStorageError(
                        "stored reasoning metadata does not match its capsule"
                    )
                self._connection.execute("COMMIT")
                transaction_started = False
                return result
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, ReasoningError):
                    raise
                raise ReasoningStorageError("could not read reason execution") from error

    def lexical_index_state(self) -> IndexState | None:
        """Return persisted derived-index state without claiming freshness."""

        with self._write_lock:
            self._require_open()
            return _index_state(self._connection)

    def replace_lexical_index(
        self, entries: Sequence[LexicalIndexEntry], ledger_revision: str
    ) -> IndexReceipt:
        """Atomically replace contentless FTS rows for an unchanged source revision."""

        if len(entries) > MAX_INDEX_ENTRIES:
            raise RetrievalResourceLimitError(
                f"lexical index has more than {MAX_INDEX_ENTRIES} entries"
            )
        ordered = tuple(sorted(entries, key=lambda entry: entry.source.source_ref))
        if tuple(entries) != ordered:
            raise RetrievalStorageError("lexical index entries must be in stable source order")
        references = tuple(entry.source.source_ref for entry in ordered)
        if len(set(references)) != len(references):
            raise RetrievalStorageError("lexical index source references must be unique")
        indexed_bytes = 0
        for entry in ordered:
            source = entry.source
            if source.source_kind == "artifact":
                expected_ref = f"artifact:{source.source_id}#chunk={source.chunk_ordinal}"
                metadata_valid = (
                    source.event_id is None
                    and source.metadata.media_type is not None
                    and source.metadata.event_type is None
                    and source.metadata.observation_kind is None
                )
            else:
                expected_ref = (
                    f"observation:{source.event_id}:{source.source_id}#chunk={source.chunk_ordinal}"
                )
                metadata_valid = (
                    source.event_id is not None
                    and source.metadata.media_type is None
                    and source.metadata.event_type is not None
                    and source.metadata.observation_kind is not None
                )
            if source.chunk_ordinal < 0 or source.source_ref != expected_ref or not metadata_valid:
                raise RetrievalStorageError(
                    f"lexical source identity is not canonical: {source.source_ref}"
                )
            try:
                indexed_bytes += len(entry.content.encode("utf-8"))
            except UnicodeEncodeError as error:
                raise RetrievalStorageError("lexical index content is not valid UTF-8") from error
            if indexed_bytes > MAX_INDEX_TEXT_BYTES:
                raise RetrievalResourceLimitError(
                    f"lexical source text exceeds {MAX_INDEX_TEXT_BYTES} UTF-8 bytes"
                )
            if (
                not entry.content.strip()
                or content_digest(entry.content) != entry.source.content_digest
            ):
                raise RetrievalStorageError(
                    f"lexical source content digest mismatch: {entry.source.source_ref}"
                )
        fingerprint = build_index_fingerprint(ledger_revision, ordered)
        fts_state_fingerprint = _expected_fts_state_fingerprint(ordered)
        receipt = IndexReceipt(
            ledger_revision=ledger_revision,
            entry_count=len(ordered),
            index_fingerprint=fingerprint,
        )
        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                transaction_started = True
                current_revision = _ledger_revision(self._connection)
                if current_revision != ledger_revision:
                    raise RetrievalRevisionMismatchError(
                        "ledger changed while the lexical index was being prepared"
                    )
                self._connection.execute(
                    "INSERT INTO lexical_fts(lexical_fts) VALUES ('delete-all')"
                )
                self._connection.execute("DELETE FROM lexical_sources")
                for row_id, entry in enumerate(ordered, start=1):
                    source = entry.source
                    self._connection.execute(
                        """
                        INSERT INTO lexical_sources(
                            row_id, source_ref, source_kind, source_id, event_id,
                            chunk_ordinal, content_digest, media_type, event_type,
                            observation_kind
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row_id,
                            source.source_ref,
                            source.source_kind,
                            source.source_id,
                            source.event_id,
                            source.chunk_ordinal,
                            source.content_digest,
                            source.metadata.media_type,
                            source.metadata.event_type,
                            source.metadata.observation_kind,
                        ),
                    )
                    self._connection.execute(
                        "INSERT INTO lexical_fts(rowid, content) VALUES (?, ?)",
                        (row_id, entry.content),
                    )
                self._connection.execute(
                    "INSERT INTO lexical_fts(lexical_fts) VALUES ('integrity-check')"
                )
                self._connection.execute(
                    """
                    INSERT INTO lexical_index_state(
                        singleton, ledger_revision, entry_count, index_fingerprint,
                        fts_state_fingerprint
                    ) VALUES (1, ?, ?, ?, ?)
                    ON CONFLICT(singleton) DO UPDATE SET
                        ledger_revision = excluded.ledger_revision,
                        entry_count = excluded.entry_count,
                        index_fingerprint = excluded.index_fingerprint,
                        fts_state_fingerprint = excluded.fts_state_fingerprint
                    """,
                    (ledger_revision, len(ordered), fingerprint, fts_state_fingerprint),
                )
                self._connection.execute("COMMIT")
                transaction_started = False
                return receipt
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, RetrievalError):
                    raise
                raise RetrievalStorageError("could not atomically rebuild lexical index") from error

    def retrieve_records(
        self, request: RetrievalRequest, compiled_query: str | None
    ) -> tuple[str, tuple[ExactRecord, ...], tuple[LexicalMatch, ...]]:
        """Execute exact then lexical selection in one consistent read transaction."""

        if not isinstance(request, RetrievalRequest):
            raise TypeError("request must be a RetrievalRequest")
        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN")
                transaction_started = True
                revision = _ledger_revision(self._connection)
                if request.ledger_revision is not None and request.ledger_revision != revision:
                    raise RetrievalRevisionMismatchError(
                        f"requested ledger revision {request.ledger_revision} "
                        f"is not current {revision}"
                    )
                exact = tuple(
                    record
                    for selector in request.exact
                    if (record := _exact_record(self._connection, selector, request.filters))
                    is not None
                )
                lexical: tuple[LexicalMatch, ...] = ()
                if request.lexical is not None:
                    if compiled_query is None:
                        raise RetrievalStorageError(
                            "validated lexical request has no compiled query"
                        )
                    state = _validated_index_state(self._connection)
                    if state is None:
                        raise StaleIndexError("lexical index has not been built for this ledger")
                    if state.ledger_revision != revision:
                        raise StaleIndexError(
                            f"lexical index covers {state.ledger_revision}, "
                            f"current ledger is {revision}"
                        )
                    lexical = _lexical_matches(
                        self._connection, compiled_query, request.filters, request.limit
                    )
                self._connection.execute("COMMIT")
                transaction_started = False
                return revision, exact, lexical
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if isinstance(error, RetrievalError):
                    raise
                if isinstance(error, IngestionError):
                    raise RetrievalStorageError(
                        "retrieval encountered invalid stored canonical data"
                    ) from error
                raise RetrievalStorageError("could not execute retrieval") from error

    def read_artifact(self, digest: str) -> ArtifactRecord | None:
        """Return canonical artifact metadata without reading raw bytes."""

        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                if not self._connection.in_transaction:
                    self._connection.execute("BEGIN")
                    transaction_started = True
                result = _select_artifact(self._connection, digest)
                if transaction_started:
                    self._connection.execute("COMMIT")
                    transaction_started = False
                return result
            except BaseException:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                raise

    def persist_artifact(self, record: ArtifactRecord) -> tuple[ArtifactRecord, bool]:
        """Insert artifact metadata or return an exactly identical existing record."""

        if not isinstance(record, ArtifactRecord):
            raise TypeError("record must be an ArtifactRecord")
        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                transaction_started = True
                existing = _select_artifact(self._connection, record.digest)
                if existing is not None:
                    if existing != record:
                        raise IngestionConflictError(
                            f"artifact digest {record.digest!r} already has different metadata"
                        )
                    self._connection.execute("COMMIT")
                    transaction_started = False
                    return existing, False
                self._connection.execute(
                    """
                    INSERT INTO artifacts(
                        digest, media_type, original_byte_size, stored_byte_size,
                        storage_encoding, created_at, provenance_json, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.digest,
                        record.media_type,
                        record.original_byte_size,
                        record.stored_byte_size,
                        record.storage_encoding,
                        record.created_at,
                        _canonical_json(record.provenance.as_dict()),
                        record.metadata_json,
                    ),
                )
                self._connection.execute("COMMIT")
                transaction_started = False
                return record, True
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if not isinstance(error, Exception):
                    raise
                if isinstance(error, IngestionError):
                    raise
                raise IngestionStorageError(
                    f"could not persist artifact metadata for {record.digest}"
                ) from error

    def read_event(self, event_id: str) -> EvidenceEventRecord | None:
        """Return one canonical event reconstructed in its persisted array order."""

        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                if not self._connection.in_transaction:
                    self._connection.execute("BEGIN")
                    transaction_started = True
                result = _select_event(self._connection, event_id)
                if transaction_started:
                    self._connection.execute("COMMIT")
                    transaction_started = False
                return result
            except BaseException:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                raise

    def persist_event(self, record: EvidenceEventRecord) -> tuple[EvidenceEventRecord, bool]:
        """Atomically append one event and all inline relationships."""

        if not isinstance(record, EvidenceEventRecord):
            raise TypeError("record must be an EvidenceEventRecord")
        with self._write_lock:
            self._require_open()
            transaction_started = False
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                transaction_started = True
                existing = _select_event(self._connection, record.event_id)
                if existing is not None and existing != record:
                    raise IngestionConflictError(
                        f"event ID {record.event_id!r} already has different content"
                    )

                missing_artifacts = _missing_ids(
                    self._connection, "artifacts", "digest", record.artifact_digests
                )
                entity_ids = tuple(
                    sorted(
                        {
                            entity_id
                            for observation in record.observations
                            for entity_id in observation.entity_ids
                        }
                    )
                )
                missing_entities = _missing_ids(
                    self._connection, "entities", "entity_id", entity_ids
                )
                if missing_artifacts or missing_entities:
                    raise MissingReferenceError(
                        "event references are missing; "
                        f"artifacts={list(missing_artifacts)!r}, "
                        f"entities={list(missing_entities)!r}"
                    )
                for digest in record.artifact_digests:
                    if _select_artifact(self._connection, digest) is None:
                        raise MissingReferenceError(
                            f"event artifact reference disappeared during transaction: {digest}"
                        )

                if existing is not None:
                    self._connection.execute("COMMIT")
                    transaction_started = False
                    return existing, False

                self._connection.execute(
                    """
                    INSERT INTO evidence_events(
                        event_id, event_type, observed_at, recorded_at, source_json, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.event_id,
                        record.event_type,
                        record.observed_at,
                        record.recorded_at,
                        _canonical_json(record.source.as_dict()),
                        record.metadata_json,
                    ),
                )
                self._connection.executemany(
                    """
                    INSERT INTO event_artifacts(event_id, digest, ordinal)
                    VALUES (?, ?, ?)
                    """,
                    (
                        (record.event_id, digest, ordinal)
                        for ordinal, digest in enumerate(record.artifact_digests)
                    ),
                )
                for ordinal, observation in enumerate(record.observations):
                    self._connection.execute(
                        """
                        INSERT INTO observations(
                            event_id, observation_id, kind, body, attributes_json, ordinal
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            record.event_id,
                            observation.observation_id,
                            observation.kind,
                            observation.body,
                            observation.attributes_json,
                            ordinal,
                        ),
                    )
                    self._connection.executemany(
                        """
                        INSERT INTO observation_entities(
                            event_id, observation_id, entity_id, ordinal
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (
                            (record.event_id, observation.observation_id, entity_id, entity_ordinal)
                            for entity_ordinal, entity_id in enumerate(observation.entity_ids)
                        ),
                    )
                self._connection.execute("COMMIT")
                transaction_started = False
                return record, True
            except BaseException as error:
                if transaction_started:
                    self._connection.execute("ROLLBACK")
                if not isinstance(error, Exception):
                    raise
                if isinstance(error, IngestionError):
                    raise
                raise IngestionStorageError(
                    f"could not persist evidence event {record.event_id}"
                ) from error

    def table_names(self) -> tuple[str, ...]:
        """Return deterministic application table names for diagnostics and tests."""

        self._require_open()
        rows = self._connection.execute(
            """
            SELECT name FROM sqlite_schema
            WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
              AND (name = 'lexical_fts' OR name NOT GLOB 'lexical_fts_*')
            ORDER BY name
            """
        ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def close(self) -> None:
        if self._closed:
            return
        with self._write_lock:
            self._connection.close()
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("SQLite ledger repository is closed")


def migration_names(migrations: Iterable[Migration] = _MIGRATIONS) -> tuple[str, ...]:
    """Return ordered migration names without opening a database."""

    return tuple(migration.name for migration in migrations)
