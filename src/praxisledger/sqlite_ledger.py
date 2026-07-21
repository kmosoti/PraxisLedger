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
from typing import Final, Self

from praxisledger.ledger import LedgerSettings

CURRENT_SCHEMA_VERSION: Final = 2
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
