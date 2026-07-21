"""Hardened SQLite adapter and ordered storage migrations."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Final, Literal, Self, cast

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

CURRENT_SCHEMA_VERSION: Final = 3
DEFAULT_BUSY_TIMEOUT_MS: Final = 5_000
MAX_BUSY_TIMEOUT_MS: Final = 60_000
_SQLITE_ASCII_LOWER_TRANSLATION: Final = str.maketrans(
    {chr(code): chr(code + 32) for code in range(ord("A"), ord("Z") + 1)}
)
_SQLITE_WHITESPACE: Final = frozenset(" \t\n\f\r")


class MigrationError(RuntimeError):
    """Raised when the storage migration chain cannot advance safely."""


class UnsafeDatabasePathError(ValueError):
    """Raised when a database path would traverse a symbolic link."""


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


def _configure_connection(connection: sqlite3.Connection, busy_timeout_ms: int) -> None:
    connection.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA trusted_schema = OFF")
    connection.execute("PRAGMA mmap_size = 0")
    journal_mode = str(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
    if journal_mode != "wal":
        raise MigrationError(f"SQLite refused WAL mode: {journal_mode}")

    connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, False)
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)


def _ensure_migration_table(connection: sqlite3.Connection) -> None:
    connection.execute(_MIGRATION_TABLE_SQL)


def _applied_versions(connection: sqlite3.Connection) -> tuple[int, ...]:
    return tuple(version for version, _ in _applied_history(connection))


def _applied_history(connection: sqlite3.Connection) -> tuple[tuple[int, str], ...]:
    rows = connection.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version"
    ).fetchall()
    return tuple((int(row[0]), str(row[1])) for row in rows)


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
    schema_rows = connection.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_schema
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name, tbl_name
        """
    ).fetchall()
    migrations = connection.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version"
    ).fetchall()
    return {
        "migrations": [[int(row[0]), str(row[1])] for row in migrations],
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
        existed = database_path.exists()
        connection = sqlite3.connect(
            database_path,
            timeout=timeout_ms / 1_000,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            connection.row_factory = sqlite3.Row
            _configure_connection(connection, timeout_ms)
            _ensure_migration_table(connection)
            _validate_installed_schema(connection)
            _apply_migrations(connection)
            _validate_installed_schema(connection)
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        except BaseException:
            connection.close()
            raise
        if not existed:
            database_path.chmod(0o600)
        return cls(database_path, connection)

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
        self._require_open()
        diagnostics = sorted(
            str(row[0]) for row in self._connection.execute("PRAGMA integrity_check").fetchall()
        )
        foreign_keys = self._connection.execute("PRAGMA foreign_key_check").fetchall()
        diagnostics.extend(
            sorted(f"foreign_key:{row[0]}:{row[1]}:{row[2]}:{row[3]}" for row in foreign_keys)
        )
        return tuple(diagnostics)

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
