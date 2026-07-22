import concurrent.futures
import sqlite3
import subprocess
import sys
import textwrap
import threading
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

import praxisledger.sqlite_ledger as sqlite_ledger
from praxisledger.ledger import Ledger
from praxisledger.sqlite_ledger import (
    CURRENT_SCHEMA_VERSION,
    MAX_SQLITE_SQL_BYTES,
    MAX_SQLITE_VALUE_BYTES,
    IntegrityCheckError,
    IntegrityCheckLimitError,
    Migration,
    MigrationError,
    SQLiteLedgerRepository,
    UnsafeDatabasePathError,
    _apply_migrations,
    _configure_connection,
    _ensure_migration_table,
    _normalize_schema_sql,
    migration_names,
)

REPO_ROOT = Path(__file__).parents[2]
V1_FIXTURE = REPO_ROOT / "fixtures/storage/sqlite-v1.sql"

EXPECTED_TABLES = (
    "artifacts",
    "chunks",
    "claim_supersessions",
    "claims",
    "edge_supersessions",
    "entities",
    "entity_aliases",
    "event_artifacts",
    "evidence_events",
    "evidence_links",
    "graph_edges",
    "graph_projection_state",
    "graph_snapshots",
    "lexical_fts",
    "lexical_index_state",
    "lexical_sources",
    "observation_entities",
    "observations",
    "projected_claim_conflicts",
    "projected_claims",
    "projected_edges",
    "projected_entities",
    "projection_metadata",
    "reasoning_executions",
    "schema_migrations",
)


def _persistent_file_state(path: Path) -> tuple[bytes, int, int, int, int, int]:
    content = path.read_bytes()
    metadata = path.stat()
    return (
        content,
        metadata.st_mode,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
        metadata.st_ino,
    )


def _sqlite_sidecars(path: Path) -> tuple[Path, ...]:
    return tuple(
        candidate
        for suffix in ("-journal", "-wal", "-shm")
        if (candidate := Path(f"{path}{suffix}")).exists()
    )


def test_public_open_creates_hardened_current_store(tmp_path: Path) -> None:
    application_directory = tmp_path / "ledger"

    with Ledger.open(application_directory, busy_timeout_ms=1_234) as ledger:
        assert ledger.database_path == (application_directory / "ledger.sqlite3").resolve()
        assert ledger.schema_version == CURRENT_SCHEMA_VERSION
        assert ledger.integrity_check() == ("ok",)
        assert ledger.schema_fingerprint().startswith("sha256:")
        assert len(ledger.schema_fingerprint()) == 71

        settings = ledger.settings()
        assert settings.journal_mode == "wal"
        assert settings.foreign_keys is True
        assert settings.trusted_schema is False
        assert settings.mmap_size == 0
        assert settings.busy_timeout_ms == 1_234
        assert settings.defensive is True
        assert settings.load_extension_enabled is False

        repository = ledger.repository
        assert isinstance(repository, SQLiteLedgerRepository)
        assert repository.table_names() == EXPECTED_TABLES
        assert (
            repository._connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) == MAX_SQLITE_VALUE_BYTES
        )
        assert (
            repository._connection.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH) == MAX_SQLITE_SQL_BYTES
        )
        assert repository._connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) == 1_000
        assert repository._connection.getlimit(sqlite3.SQLITE_LIMIT_ATTACHED) == 0
        with pytest.raises(sqlite3.OperationalError, match="not authorized"):
            repository._connection.load_extension("untrusted-extension")
        assert not hasattr(ledger, "execute")

    assert application_directory.stat().st_mode & 0o777 == 0o700
    assert (application_directory / "ledger.sqlite3").stat().st_mode & 0o777 == 0o600
    with pytest.raises(RuntimeError, match="closed"):
        _ = ledger.schema_version


def test_existing_malformed_and_foreign_databases_fail_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    malformed = tmp_path / "malformed.sqlite3"
    malformed.write_bytes(b"not a sqlite database\x00with hostile input")
    malformed.chmod(0o640)

    malformed_before = _persistent_file_state(malformed)
    with pytest.raises(
        (IntegrityCheckError, MigrationError), match=r"SQLite (?:database|integrity)"
    ):
        SQLiteLedgerRepository.open(malformed)
    assert _persistent_file_state(malformed) == malformed_before
    assert _sqlite_sidecars(malformed) == ()

    foreign = tmp_path / "foreign.sqlite3"
    with closing(sqlite3.connect(foreign)) as connection, connection:
        connection.execute("CREATE TABLE unrelated(value TEXT) STRICT")
    foreign_before = _persistent_file_state(foreign)

    with pytest.raises(MigrationError, match="not a PraxisLedger store"):
        SQLiteLedgerRepository.open(foreign)
    assert _persistent_file_state(foreign) == foreign_before
    assert _sqlite_sidecars(foreign) == ()

    monkeypatch.setattr(sqlite_ledger, "PREFLIGHT_SCHEMA_PROGRESS_INTERVAL", 1)
    monkeypatch.setattr(sqlite_ledger, "MAX_PREFLIGHT_SCHEMA_PROGRESS_CALLBACKS", 0)
    with pytest.raises(IntegrityCheckLimitError, match="schema validation exceeded"):
        SQLiteLedgerRepository.open(foreign)
    assert _persistent_file_state(foreign) == foreign_before
    assert _sqlite_sidecars(foreign) == ()

    with closing(sqlite3.connect(f"{foreign.as_uri()}?mode=ro", uri=True)) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name"
        ).fetchall() == [("unrelated",)]


@pytest.mark.parametrize(
    ("version", "name", "message"),
    [
        ("not-an-integer", "base_schema", "non-integer version"),
        (1, sqlite3.Binary(b"base_schema"), "non-text name"),
    ],
)
def test_preflight_normalizes_invalid_migration_history_types(
    tmp_path: Path, version: object, name: object, message: str
) -> None:
    database_path = tmp_path / f"invalid-history-{message}.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute("CREATE TABLE schema_migrations(version, name, applied_at)")
        connection.execute(
            "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
            (version, name, "2026-07-22T00:00:00Z"),
        )

    before = _persistent_file_state(database_path)
    with pytest.raises(MigrationError, match=message):
        SQLiteLedgerRepository.open(database_path)
    assert _persistent_file_state(database_path) == before
    assert _sqlite_sidecars(database_path) == ()


def test_rejected_wal_recovery_snapshot_does_not_mutate_source_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application_directory = tmp_path / "ledger"
    with Ledger.open(application_directory):
        pass

    database_path = application_directory / "ledger.sqlite3"
    child = textwrap.dedent(
        """
        import os
        import sqlite3
        import sys

        connection = sqlite3.connect(sys.argv[1], isolation_level=None)
        connection.execute("CREATE TABLE unexpected(value TEXT) STRICT")
        os._exit(23)
        """
    )
    interrupted = subprocess.run(
        [sys.executable, "-c", child, str(database_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert interrupted.returncode == 23

    source_paths = (
        database_path,
        Path(f"{database_path}-wal"),
        Path(f"{database_path}-shm"),
    )
    assert all(path.exists() for path in source_paths)
    before = {path: _persistent_file_state(path) for path in source_paths}

    with pytest.raises(MigrationError, match="schema does not match recorded migration history"):
        Ledger.open(application_directory)

    assert {path: _persistent_file_state(path) for path in source_paths} == before
    assert _sqlite_sidecars(database_path) == source_paths[1:]

    monkeypatch.setattr(
        sqlite_ledger,
        "MAX_PREFLIGHT_SNAPSHOT_BYTES",
        database_path.stat().st_size - 1,
    )
    with pytest.raises(IntegrityCheckLimitError, match="recovery snapshot exceeds"):
        Ledger.open(application_directory)
    assert {path: _persistent_file_state(path) for path in source_paths} == before


def test_preflight_rejects_rollback_journals_and_nonregular_sidecars(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "ledger.sqlite3"
    with SQLiteLedgerRepository.open(database_path):  # type: ignore[attr-defined]
        pass

    journal_path = Path(f"{database_path}-journal")
    journal_path.write_bytes(b"untrusted rollback state")
    before = _persistent_file_state(database_path)
    with pytest.raises(MigrationError, match="explicit recovery operation"):
        SQLiteLedgerRepository.open(database_path)
    assert _persistent_file_state(database_path) == before
    assert journal_path.read_bytes() == b"untrusted rollback state"

    journal_path.unlink()
    shm_path = Path(f"{database_path}-shm")
    shm_path.mkdir()
    with pytest.raises(MigrationError, match="sidecar must be a regular file"):
        SQLiteLedgerRepository.open(database_path)
    assert _persistent_file_state(database_path) == before


def test_preflight_rejects_nonregular_main_before_sqlite_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_path = tmp_path / "ledger.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database_path.unlink(missing_ok=True)
    sqlite_ledger.os.mkfifo(database_path)

    def fail_if_sqlite_opened(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        raise AssertionError("SQLite must not receive a nonregular main database path")

    monkeypatch.setattr(sqlite_ledger.sqlite3, "connect", fail_if_sqlite_opened)
    with pytest.raises(MigrationError, match="database must be a regular file"):
        SQLiteLedgerRepository.open(database_path)
    assert database_path.is_fifo()

    def fail_inspection(_path: Path) -> object:
        raise PermissionError("simulated inspection failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite_ledger.os, "lstat", fail_inspection)
        with pytest.raises(MigrationError, match="database could not be inspected"):
            sqlite_ledger._require_existing_regular_database(database_path)


def test_private_preflight_copy_maps_file_and_io_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(MigrationError, match="snapshot file could not be opened"):
        sqlite_ledger._copy_preflight_file(missing, tmp_path / "missing-copy", 10)

    source_directory = tmp_path / "source-directory"
    source_directory.mkdir()
    with pytest.raises(MigrationError, match="snapshot file must be regular"):
        sqlite_ledger._copy_preflight_file(source_directory, tmp_path / "dir-copy", 10)

    source = tmp_path / "source.sqlite3"
    source.write_bytes(b"snapshot")
    with pytest.raises(MigrationError, match="snapshot could not be created"):
        sqlite_ledger._copy_preflight_file(source, tmp_path / "missing-parent" / "copy.sqlite3", 10)

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite_ledger.os, "read", lambda _fd, _size: b"")
        with pytest.raises(MigrationError, match="changed while reading"):
            sqlite_ledger._copy_preflight_file(source, tmp_path / "short-copy", 10)

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite_ledger.os, "write", lambda _fd, _value: 0)
        with pytest.raises(MigrationError, match="snapshot write failed"):
            sqlite_ledger._copy_preflight_file(source, tmp_path / "zero-write-copy", 10)

    class ShortMetadata:
        st_mode = source.stat().st_mode
        st_size = 0

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite_ledger.os, "fstat", lambda _fd: ShortMetadata())
        with pytest.raises(MigrationError, match="changed while reading"):
            sqlite_ledger._copy_preflight_file(source, tmp_path / "grown-copy", 10)

    def fail_read(_fd: int, _size: int) -> bytes:
        raise OSError("simulated read failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite_ledger.os, "read", fail_read)
        with pytest.raises(MigrationError, match="snapshot failed"):
            sqlite_ledger._copy_preflight_file(source, tmp_path / "failed-copy", 10)


def test_preflight_maps_snapshot_schema_and_handler_cleanup_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(MigrationError, match="could not be opened read-only"):
        sqlite_ledger._preflight_database_snapshot(
            tmp_path / "missing.sqlite3", 1_000, immutable=True
        )

    foreign = tmp_path / "foreign.sqlite3"
    with closing(sqlite3.connect(foreign)) as connection, connection:
        connection.execute("CREATE TABLE unrelated(value TEXT) STRICT")

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite_ledger, "_integrity_diagnostics", lambda *_args, **_kwargs: ("bad",))
        with pytest.raises(IntegrityCheckError, match="failed its preflight"):
            sqlite_ledger._preflight_database_snapshot(foreign, 1_000, immutable=True)

    def fail_configuration(_connection: sqlite3.Connection, _timeout: int) -> None:
        raise sqlite3.OperationalError("simulated configuration failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite_ledger, "_configure_connection_security", fail_configuration)
        with pytest.raises(MigrationError, match="database preflight failed"):
            sqlite_ledger._preflight_database_snapshot(foreign, 1_000, immutable=True)

    with closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
        _ensure_migration_table(connection)
        with monkeypatch.context() as scoped:
            scoped.setattr(
                sqlite_ledger,
                "_validate_installed_schema",
                lambda _connection: (_ for _ in ()).throw(
                    sqlite3.OperationalError("simulated schema failure")
                ),
            )
            with pytest.raises(MigrationError, match="schema validation failed"):
                sqlite_ledger._validate_preflight_schema(connection)

    class Cursor:
        def fetchone(self) -> tuple[int]:
            return (1,)

        def __iter__(self) -> object:
            return iter((("ok",),))

    class CleanupFailureConnection:
        def set_progress_handler(self, callback: object, _instructions: int) -> None:
            if callback is None:
                raise sqlite3.OperationalError("simulated cleanup failure")

        def execute(self, _statement: str) -> Cursor:
            return Cursor()

    fake_connection = cast(sqlite3.Connection, CleanupFailureConnection())
    with pytest.raises(IntegrityCheckError, match="could not clear its progress handler"):
        sqlite_ledger._integrity_diagnostics(fake_connection, include_foreign_keys=False)

    with monkeypatch.context() as scoped:
        scoped.setattr(sqlite_ledger, "_validate_installed_schema", lambda _connection: None)
        with pytest.raises(IntegrityCheckError, match="could not clear its progress handler"):
            sqlite_ledger._validate_preflight_schema(
                cast(sqlite3.Connection, CleanupFailureConnection())
            )


def test_connection_setup_and_open_failures_remain_typed_and_release_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as connection,
        pytest.raises(MigrationError, match="refused WAL mode"),
    ):
        _configure_connection(connection, 1_000)

    class EmptyCursor:
        def __iter__(self) -> object:
            return iter(())

    class EmptyIntegrityConnection:
        def set_progress_handler(self, _callback: object, _instructions: int) -> None:
            pass

        def execute(self, _statement: str) -> EmptyCursor:
            return EmptyCursor()

    with pytest.raises(IntegrityCheckError, match="returned no diagnostics"):
        sqlite_ledger._integrity_diagnostics(
            cast(sqlite3.Connection, EmptyIntegrityConnection()),
            include_foreign_keys=False,
        )

    with monkeypatch.context() as scoped:
        scoped.setattr(
            sqlite_ledger.sqlite3,
            "connect",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                sqlite3.OperationalError("simulated open failure")
            ),
        )
        failed_open = tmp_path / "connect-failure.sqlite3"
        with pytest.raises(MigrationError, match="could not be opened for migration"):
            SQLiteLedgerRepository.open(failed_open)
        assert failed_open not in sqlite_ledger._INITIALIZING_DATABASES

    cases: tuple[tuple[BaseException, type[BaseException], str], ...] = (
        (MigrationError("typed migration"), MigrationError, "typed migration"),
        (
            sqlite3.OperationalError("raw SQLite failure"),
            MigrationError,
            "database migration failed",
        ),
        (ValueError("unexpected value"), ValueError, "unexpected value"),
        (KeyboardInterrupt("interrupted"), KeyboardInterrupt, "interrupted"),
    )
    for index, (failure, expected_type, message) in enumerate(cases):
        database_path = tmp_path / f"setup-failure-{index}.sqlite3"

        def fail_configuration(
            _connection: sqlite3.Connection,
            _timeout: int,
            *,
            selected: BaseException = failure,
        ) -> None:
            raise selected

        with monkeypatch.context() as scoped:
            scoped.setattr(sqlite_ledger, "_configure_connection", fail_configuration)
            with pytest.raises(expected_type, match=message):
                SQLiteLedgerRepository.open(database_path)
        assert database_path not in sqlite_ledger._INITIALIZING_DATABASES


def test_existing_schema_is_hardened_before_every_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_path = tmp_path / "ledger.sqlite3"
    with SQLiteLedgerRepository.open(database_path):  # type: ignore[attr-defined]
        pass

    original_validate = sqlite_ledger._validate_installed_schema
    observed_settings: list[tuple[bool, bool, bool, int, int]] = []

    def assert_hardened_before_validation(
        connection: sqlite3.Connection,
        migrations: tuple[Migration, ...] = sqlite_ledger._MIGRATIONS,
    ) -> None:
        observed_settings.append(
            (
                bool(connection.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE)),
                bool(connection.getconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA)),
                bool(connection.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION)),
                int(connection.execute("PRAGMA mmap_size").fetchone()[0]),
                connection.getlimit(sqlite3.SQLITE_LIMIT_ATTACHED),
            )
        )
        original_validate(connection, migrations)

    monkeypatch.setattr(
        sqlite_ledger, "_validate_installed_schema", assert_hardened_before_validation
    )
    with SQLiteLedgerRepository.open(database_path):  # type: ignore[attr-defined]
        pass

    assert len(observed_settings) == 3
    assert set(observed_settings) == {(True, False, False, 0, 0)}


def test_schema_and_migration_metadata_reads_enforce_materialization_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with SQLiteLedgerRepository.open(tmp_path / "ledger.sqlite3") as repository:  # type: ignore[attr-defined]
        connection = repository._connection

        monkeypatch.setattr(sqlite_ledger, "MAX_MIGRATION_HISTORY_ENTRIES", 0)
        with pytest.raises(MigrationError, match="more than 0 migration entries"):
            sqlite_ledger._applied_history(connection)

        monkeypatch.setattr(sqlite_ledger, "MAX_MIGRATION_HISTORY_ENTRIES", 256)
        monkeypatch.setattr(sqlite_ledger, "MAX_MIGRATION_HISTORY_BYTES", 0)
        with pytest.raises(MigrationError, match="migration history exceeds 0 stored bytes"):
            sqlite_ledger._applied_history(connection)

        monkeypatch.setattr(sqlite_ledger, "MAX_MIGRATION_HISTORY_BYTES", 64 * 1024)
        monkeypatch.setattr(sqlite_ledger, "MAX_SCHEMA_OBJECTS", 0)
        with pytest.raises(MigrationError, match="more than 0 schema objects"):
            sqlite_ledger._schema_document(connection)

        monkeypatch.setattr(sqlite_ledger, "MAX_SCHEMA_OBJECTS", 256)
        monkeypatch.setattr(sqlite_ledger, "MAX_SCHEMA_TEXT_BYTES", 0)
        with pytest.raises(MigrationError, match="schema exceeds 0 stored bytes"):
            sqlite_ledger._schema_document(connection)


def test_integrity_check_reports_foreign_keys_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application_directory = tmp_path / "ledger"
    with Ledger.open(application_directory):
        pass

    database_path = application_directory / "ledger.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            """
            INSERT INTO observations(
                event_id, observation_id, kind, body, attributes_json, ordinal
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("evt_missing", "obs_orphan", "test.value", "orphan", "{}", 0),
        )

    with Ledger.open(application_directory) as ledger:
        assert ledger.integrity_check() == (
            "ok",
            "foreign_key:observations:None:evidence_events:0",
        )
        monkeypatch.setattr(sqlite_ledger, "MAX_INTEGRITY_DIAGNOSTICS", 1)
        with pytest.raises(IntegrityCheckLimitError, match="diagnostics exceed 1 entries"):
            ledger.integrity_check()


def test_integrity_check_resource_failures_clear_the_progress_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        monkeypatch.setattr(sqlite_ledger, "INTEGRITY_PROGRESS_INTERVAL", 1)
        monkeypatch.setattr(sqlite_ledger, "MAX_INTEGRITY_PROGRESS_CALLBACKS", 0)
        with pytest.raises(IntegrityCheckLimitError, match="instruction budget"):
            ledger.integrity_check()

        monkeypatch.setattr(sqlite_ledger, "INTEGRITY_PROGRESS_INTERVAL", 1_000)
        monkeypatch.setattr(sqlite_ledger, "MAX_INTEGRITY_PROGRESS_CALLBACKS", 100_000)
        assert ledger.integrity_check() == ("ok",)

        monkeypatch.setattr(sqlite_ledger, "MAX_INTEGRITY_DIAGNOSTIC_BYTES", 1)
        with pytest.raises(IntegrityCheckLimitError, match="UTF-8 bytes"):
            ledger.integrity_check()

        monkeypatch.setattr(sqlite_ledger, "MAX_INTEGRITY_DIAGNOSTIC_BYTES", 64 * 1024)
        assert ledger.integrity_check() == ("ok",)


def test_integrity_check_maps_sqlite_failures_to_storage_error(tmp_path: Path) -> None:
    repository = SQLiteLedgerRepository.open(tmp_path / "ledger.sqlite3")
    repository._connection.close()
    try:
        with pytest.raises(IntegrityCheckError, match="integrity check failed") as captured:
            repository.integrity_check()
        assert type(captured.value) is IntegrityCheckError
    finally:
        repository.close()


def test_reopen_is_idempotent_and_schema_fingerprint_is_reproducible(tmp_path: Path) -> None:
    first_directory = tmp_path / "first"
    second_directory = tmp_path / "second"

    with Ledger.open(first_directory) as first:
        fingerprint = first.schema_fingerprint()

    with Ledger.open(first_directory) as reopened:
        assert reopened.schema_fingerprint() == fingerprint

    with Ledger.open(second_directory) as second:
        assert second.schema_fingerprint() == fingerprint

    with closing(sqlite3.connect(first_directory / "ledger.sqlite3")) as connection:
        versions = connection.execute(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert versions == [
        (1, "canonical_evidence"),
        (2, "derived_projections"),
        (3, "observation_order"),
        (4, "lexical_retrieval"),
        (5, "temporal_graph_projection"),
        (6, "reasoning_executions"),
    ]


def test_checked_in_v1_fixture_upgrades_without_losing_identity(tmp_path: Path) -> None:
    application_directory = tmp_path / "fixture"
    application_directory.mkdir()
    database_path = application_directory / "ledger.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executescript(V1_FIXTURE.read_text(encoding="utf-8"))

    with Ledger.open(application_directory) as ledger:
        assert ledger.schema_version == CURRENT_SCHEMA_VERSION
        assert ledger.integrity_check() == ("ok",)
        upgraded_fingerprint = ledger.schema_fingerprint()

    with Ledger.open(tmp_path / "fresh") as fresh:
        assert upgraded_fingerprint == fresh.schema_fingerprint()

    with closing(sqlite3.connect(database_path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        artifact = connection.execute("SELECT digest FROM artifacts").fetchone()
        event = connection.execute("SELECT event_id FROM evidence_events").fetchone()
        observation = connection.execute(
            "SELECT event_id, observation_id FROM observations"
        ).fetchone()
        entity_reference = connection.execute(
            "SELECT event_id, observation_id, entity_id FROM observation_entities"
        ).fetchone()
        versions = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()

    assert artifact == ("sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",)
    assert event == ("evt_migration_fixture",)
    assert observation == ("evt_migration_fixture", "obs_migration_fixture")
    assert entity_reference == (
        "evt_migration_fixture",
        "obs_migration_fixture",
        "ent_migration_fixture",
    )
    assert versions == [(1,), (2,), (3,), (4,), (5,), (6,)]


def test_v3_migration_backfills_legacy_observation_order_deterministically(
    tmp_path: Path,
) -> None:
    application_directory = tmp_path / "v2-order"
    application_directory.mkdir()
    database_path = application_directory / "ledger.sqlite3"
    connection = sqlite3.connect(database_path, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        _configure_connection(connection, 1_000)
        _ensure_migration_table(connection)
        _apply_migrations(connection, _current_migrations()[:2])
        connection.execute(
            """
            INSERT INTO evidence_events(
                event_id, event_type, observed_at, recorded_at, source_json
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                "evt_legacy_order",
                "test.event",
                "2026-07-21T00:00:00Z",
                "2026-07-21T00:00:01Z",
                '{"system":"migration-test"}',
            ),
        )
        connection.executemany(
            """
            INSERT INTO observations(event_id, observation_id, kind, body)
            VALUES (?, ?, ?, ?)
            """,
            (
                ("evt_legacy_order", "obs_zeta", "test.value", "Zeta"),
                ("evt_legacy_order", "obs_alpha", "test.value", "Alpha"),
            ),
        )
    finally:
        connection.close()

    with Ledger.open(application_directory) as ledger:
        event = ledger.repository.read_event("evt_legacy_order")
        assert event is not None
        assert [item.observation_id for item in event.observations] == [
            "obs_alpha",
            "obs_zeta",
        ]

    with closing(sqlite3.connect(database_path)) as upgraded:
        rows = upgraded.execute(
            """
            SELECT observation_id, ordinal
            FROM observations
            WHERE event_id = ?
            ORDER BY ordinal
            """,
            ("evt_legacy_order",),
        ).fetchall()
    assert rows == [("obs_alpha", 0), ("obs_zeta", 1)]


def test_v3_migration_backfill_is_window_ranked_at_legacy_scale(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy-scale.sqlite3"
    connection = sqlite3.connect(database_path, isolation_level=None)
    progress_calls = 0
    try:
        connection.row_factory = sqlite3.Row
        _configure_connection(connection, 1_000)
        _ensure_migration_table(connection)
        _apply_migrations(connection, _current_migrations()[:2])
        connection.execute(
            """
            INSERT INTO evidence_events(
                event_id, event_type, observed_at, recorded_at, source_json
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                "evt_legacy_scale",
                "test.event",
                "2026-07-21T00:00:00Z",
                "2026-07-21T00:00:01Z",
                '{"system":"migration-test"}',
            ),
        )
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany(
            """
            INSERT INTO observations(event_id, observation_id, kind, body)
            VALUES (?, ?, ?, ?)
            """,
            (
                (
                    "evt_legacy_scale",
                    f"obs_{index:05d}",
                    "test.value",
                    "legacy value",
                )
                for index in reversed(range(4_096))
            ),
        )
        connection.execute("COMMIT")

        def stop_quadratic_backfill() -> int:
            nonlocal progress_calls
            progress_calls += 1
            return int(progress_calls > 2_000)

        connection.set_progress_handler(stop_quadratic_backfill, 1_000)
        _apply_migrations(connection)
        connection.set_progress_handler(None, 0)

        summary = connection.execute(
            """
            SELECT count(*), min(ordinal), max(ordinal), count(DISTINCT ordinal)
            FROM observations
            WHERE event_id = ?
            """,
            ("evt_legacy_scale",),
        ).fetchone()
        assert summary is not None
        assert tuple(summary) == (4_096, 0, 4_095, 4_096)
        assert progress_calls <= 2_000
    finally:
        connection.set_progress_handler(None, 0)
        connection.close()


def test_v4_migration_adds_builtin_contentless_fts_without_source_rows(tmp_path: Path) -> None:
    database_path = tmp_path / "v3.sqlite3"
    connection = sqlite3.connect(database_path, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        _configure_connection(connection, 1_000)
        _ensure_migration_table(connection)
        _apply_migrations(connection, _current_migrations()[:3])
        assert (
            connection.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0] == 1
        )

        _apply_migrations(connection)
        migration = connection.execute(
            "SELECT name FROM schema_migrations WHERE version = 4"
        ).fetchone()
        fts_sql = str(
            connection.execute(
                "SELECT sql FROM sqlite_schema WHERE name = 'lexical_fts'"
            ).fetchone()[0]
        )
        assert migration[0] == "lexical_retrieval"
        assert "content=''" in fts_sql
        assert "fts_state_fingerprint" in {
            str(row[1]) for row in connection.execute("PRAGMA table_info(lexical_index_state)")
        }
        assert connection.execute("SELECT count(*) FROM lexical_sources").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM lexical_fts").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM lexical_index_state").fetchone()[0] == 0
    finally:
        connection.close()


def test_failed_migration_rolls_back_schema_and_version(tmp_path: Path) -> None:
    database_path = tmp_path / "ledger.sqlite3"
    with SQLiteLedgerRepository.open(database_path) as repository:  # type: ignore[attr-defined]
        assert repository.schema_version == CURRENT_SCHEMA_VERSION

    connection = sqlite3.connect(database_path, isolation_level=None)
    try:
        _configure_connection(connection, 1_000)
        _ensure_migration_table(connection)
        broken = Migration(
            version=7,
            name="broken",
            statements=(
                "CREATE TABLE migration_should_rollback(value TEXT) STRICT",
                "THIS IS NOT SQL",
            ),
        )
        with pytest.raises(MigrationError, match=r"migration 7 .* failed"):
            _apply_migrations(connection, (*_current_migrations(), broken))

        table = connection.execute(
            "SELECT name FROM sqlite_schema WHERE name = 'migration_should_rollback'"
        ).fetchone()
        version = connection.execute(
            "SELECT version FROM schema_migrations WHERE version = 7"
        ).fetchone()
        assert table is None
        assert version is None
    finally:
        connection.close()


def test_interrupted_migration_rolls_back_and_recovers_on_reopen(tmp_path: Path) -> None:
    database_path = tmp_path / "ledger.sqlite3"
    child = textwrap.dedent(
        """
        import os
        import sqlite3
        import sys

        from praxisledger.sqlite_ledger import _configure_connection, _ensure_migration_table

        connection = sqlite3.connect(sys.argv[1], isolation_level=None)
        _configure_connection(connection, 1_000)
        _ensure_migration_table(connection)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE interrupted_migration(value TEXT) STRICT")
        connection.execute(
            "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
            (1, "canonical_evidence", "2026-07-21T00:00:00Z"),
        )
        os._exit(23)
        """
    )

    interrupted = subprocess.run(
        [sys.executable, "-c", child, str(database_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert interrupted.returncode == 23

    with Ledger.open(tmp_path) as ledger:
        assert ledger.schema_version == CURRENT_SCHEMA_VERSION
        assert ledger.integrity_check() == ("ok",)

    with closing(sqlite3.connect(database_path)) as connection:
        interrupted_table = connection.execute(
            "SELECT name FROM sqlite_schema WHERE name = 'interrupted_migration'"
        ).fetchone()
        versions = connection.execute(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        ).fetchall()

    assert interrupted_table is None
    assert versions == [
        (1, "canonical_evidence"),
        (2, "derived_projections"),
        (3, "observation_order"),
        (4, "lexical_retrieval"),
        (5, "temporal_graph_projection"),
        (6, "reasoning_executions"),
    ]


def _current_migrations() -> tuple[Migration, ...]:
    from praxisledger.sqlite_ledger import _MIGRATIONS

    return _MIGRATIONS


def test_migration_chain_rejects_gaps_and_unknown_database_versions(tmp_path: Path) -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        connection.execute(
            "CREATE TABLE schema_migrations("
            "version INTEGER PRIMARY KEY, "
            "name TEXT UNIQUE NOT NULL, "
            "applied_at TEXT NOT NULL"
            ") STRICT"
        )
        with pytest.raises(MigrationError, match="contiguous"):
            _apply_migrations(connection, (Migration(2, "gap", ("SELECT 1",)),))
        with pytest.raises(MigrationError, match="names must be unique"):
            _apply_migrations(
                connection,
                (
                    Migration(1, "duplicate", ("SELECT 1",)),
                    Migration(2, "duplicate", ("SELECT 1",)),
                ),
            )

        connection.execute(
            "INSERT INTO schema_migrations VALUES (99, 'future', '2026-07-20T00:00:00Z')"
        )
        with pytest.raises(MigrationError, match="unknown migration"):
            _apply_migrations(connection)

        connection.execute("DELETE FROM schema_migrations")
        connection.execute(
            "INSERT INTO schema_migrations VALUES (1, 'wrong-name', '2026-07-20T00:00:00Z')"
        )
        with pytest.raises(MigrationError, match="name mismatch"):
            _apply_migrations(connection)

        connection.execute("DELETE FROM schema_migrations")
        connection.execute(
            "INSERT INTO schema_migrations VALUES (2, 'derived_projections', "
            "'2026-07-20T00:00:00Z')"
        )
        with pytest.raises(MigrationError, match="history has gaps"):
            _apply_migrations(connection)
    finally:
        connection.close()


def test_open_rejects_schema_that_does_not_match_recorded_migrations(tmp_path: Path) -> None:
    forged_database = tmp_path / "forged.sqlite3"
    with closing(sqlite3.connect(forged_database)) as connection, connection:
        connection.execute(
            "CREATE TABLE schema_migrations("
            "version INTEGER PRIMARY KEY, "
            "name TEXT UNIQUE NOT NULL, "
            "applied_at TEXT NOT NULL"
            ") STRICT"
        )
        connection.executemany(
            "INSERT INTO schema_migrations VALUES (?, ?, ?)",
            (
                (1, "canonical_evidence", "2026-07-21T00:00:00Z"),
                (2, "derived_projections", "2026-07-21T00:00:01Z"),
            ),
        )

    forged_before = _persistent_file_state(forged_database)
    with pytest.raises(MigrationError, match="schema does not match recorded migration history"):
        SQLiteLedgerRepository.open(forged_database)
    assert _persistent_file_state(forged_database) == forged_before
    assert _sqlite_sidecars(forged_database) == ()

    application_directory = tmp_path / "altered"
    with Ledger.open(application_directory):
        pass
    with closing(sqlite3.connect(application_directory / "ledger.sqlite3")) as connection:
        connection.execute("CREATE TABLE unexpected(value TEXT) STRICT")

    altered_database = application_directory / "ledger.sqlite3"
    altered_before = _persistent_file_state(altered_database)
    altered_sidecars_before = _sqlite_sidecars(altered_database)
    with pytest.raises(MigrationError, match="schema does not match recorded migration history"):
        Ledger.open(application_directory)
    assert _persistent_file_state(altered_database) == altered_before
    assert _sqlite_sidecars(altered_database) == altered_sidecars_before


def test_open_rejects_unicode_identifier_casefold_collision(tmp_path: Path) -> None:
    application_directory = tmp_path / "unicode-identifier"
    with Ledger.open(application_directory):
        pass

    with closing(sqlite3.connect(application_directory / "ledger.sqlite3")) as connection:
        connection.execute("ALTER TABLE claims RENAME COLUMN status TO \u017ftatus")

    with pytest.raises(MigrationError, match="schema does not match recorded migration history"):
        Ledger.open(application_directory)


def test_open_rejects_non_ascii_whitespace_identifier_collision(tmp_path: Path) -> None:
    application_directory = tmp_path / "unicode-whitespace-identifier"
    with Ledger.open(application_directory):
        pass

    with closing(sqlite3.connect(application_directory / "ledger.sqlite3")) as connection:
        connection.execute("ALTER TABLE claims RENAME COLUMN status TO status\u00a0")

    with pytest.raises(MigrationError, match="schema does not match recorded migration history"):
        Ledger.open(application_directory)


def test_value_claim_requires_a_non_null_json_payload(tmp_path: Path) -> None:
    application_directory = tmp_path / "claims"
    with Ledger.open(application_directory):
        pass

    with closing(sqlite3.connect(application_directory / "ledger.sqlite3")) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            "INSERT INTO entities(entity_id, entity_type, name, first_observed_at) "
            "VALUES (?, ?, ?, ?)",
            ("ent_subject", "test.subject", "Subject", "2026-07-21T00:00:00Z"),
        )
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            connection.execute(
                """
                INSERT INTO claims(
                    claim_id, subject_entity_id, predicate, object_kind,
                    object_entity_id, object_json, valid_from, confidence, status, derived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "claim_missing_value",
                    "ent_subject",
                    "test.value",
                    "value",
                    None,
                    None,
                    "2026-07-21T00:00:00Z",
                    1.0,
                    "accepted",
                    "2026-07-21T00:00:01Z",
                ),
            )


def test_concurrent_open_serializes_migrations(tmp_path: Path) -> None:
    application_directory = tmp_path / "shared"

    def open_and_read_version(_: int) -> tuple[int, str]:
        with Ledger.open(application_directory) as ledger:
            return ledger.schema_version, ledger.schema_fingerprint()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(open_and_read_version, range(16)))

    assert {version for version, _ in results} == {CURRENT_SCHEMA_VERSION}
    assert len({fingerprint for _, fingerprint in results}) == 1


def test_schema_validation_uses_one_snapshot_during_concurrent_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application_directory = tmp_path / "concurrent-upgrade"
    application_directory.mkdir()
    database_path = application_directory / "ledger.sqlite3"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executescript(V1_FIXTURE.read_text(encoding="utf-8"))
        connection.execute("PRAGMA journal_mode = WAL")

    original_applied_history = sqlite_ledger._applied_history
    history_captured = threading.Event()
    migration_committed = threading.Event()

    def pause_after_v1_history(
        connection: sqlite3.Connection,
    ) -> tuple[tuple[int, str], ...]:
        history = original_applied_history(connection)
        if (
            threading.current_thread().name.startswith("snapshot-validator")
            and history == ((1, "canonical_evidence"),)
            and not history_captured.is_set()
        ):
            history_captured.set()
            assert migration_committed.wait(timeout=5)
        return history

    monkeypatch.setattr(sqlite_ledger, "_applied_history", pause_after_v1_history)

    def open_after_stale_history() -> tuple[int, str]:
        with Ledger.open(application_directory) as ledger:
            return ledger.schema_version, ledger.schema_fingerprint()

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="snapshot-validator"
    ) as executor:
        first = executor.submit(open_after_stale_history)
        assert history_captured.wait(timeout=5)
        try:
            with Ledger.open(application_directory) as concurrent_opener:
                concurrent_result = (
                    concurrent_opener.schema_version,
                    concurrent_opener.schema_fingerprint(),
                )
        finally:
            migration_committed.set()
        first_result = first.result(timeout=5)

    assert first_result == concurrent_result
    assert first_result[0] == CURRENT_SCHEMA_VERSION


def test_rejects_unsafe_paths_and_invalid_busy_timeout(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    symlink = tmp_path / "linked"
    symlink.symlink_to(target, target_is_directory=True)

    with pytest.raises(ValueError, match="must not be a symlink"):
        Ledger.open(symlink)

    nested_application = symlink / "created-before-rejection"
    with pytest.raises(UnsafeDatabasePathError, match="must not traverse a symlink"):
        Ledger.open(nested_application)
    assert not (target / "created-before-rejection").exists()

    database_target = tmp_path / "database-target.sqlite3"
    database_target.touch()
    database_link = tmp_path / "database-link.sqlite3"
    database_link.symlink_to(database_target)
    with pytest.raises(UnsafeDatabasePathError, match="must not traverse a symlink"):
        SQLiteLedgerRepository.open(database_link)
    with pytest.raises(UnsafeDatabasePathError, match="must not traverse a symlink"):
        SQLiteLedgerRepository.open(symlink / "nested" / "ledger.sqlite3")

    with pytest.raises(TypeError, match="must be an integer"):
        Ledger.open(tmp_path / "invalid-type", busy_timeout_ms=True)
    with pytest.raises(ValueError, match="between"):
        Ledger.open(tmp_path / "invalid-range", busy_timeout_ms=60_001)

    not_a_directory = tmp_path / "file"
    not_a_directory.write_text("not a directory", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        Ledger.open(not_a_directory)

    blocked_store = tmp_path / "blocked-store"
    blocked_store.mkdir()
    artifact_path = blocked_store / "artifacts"
    artifact_path.write_text("not a directory", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        Ledger.open(blocked_store)
    artifact_path.unlink()
    with Ledger.open(blocked_store) as reopened_after_cleanup:
        assert reopened_after_cleanup.integrity_check() == ("ok",)


def test_close_is_idempotent_and_migration_names_are_ordered(tmp_path: Path) -> None:
    repository = SQLiteLedgerRepository.open(tmp_path / "ledger.sqlite3")
    repository.close()
    repository.close()
    assert migration_names() == (
        "canonical_evidence",
        "derived_projections",
        "observation_order",
        "lexical_retrieval",
        "temporal_graph_projection",
        "reasoning_executions",
    )


def test_schema_fingerprint_normalizer_preserves_sql_tokens() -> None:
    formatted = """
        -- formatting must not become identity
        CREATE TABLE Example (
            amount INTEGER CHECK (amount >= 0 AND amount != 4),
            note TEXT DEFAULT 'A''B',
            [Bracketed] TEXT,
            `Backtick` TEXT,
            "Double" TEXT
        );
    """
    compact = (
        "create table example(amount integer check(amount>=0 and amount!=4),"
        "note text default 'A''B',[Bracketed] text,`Backtick` text,\"Double\" text)"
        "/* trailing comment */"
    )
    assert _normalize_schema_sql(formatted) == _normalize_schema_sql(compact)
    assert _normalize_schema_sql("SELECT 1 -- trailing") == "select 1"
    assert _normalize_schema_sql("SELECT Status") == _normalize_schema_sql("select status")
    assert _normalize_schema_sql("SELECT \u017ftatus") != _normalize_schema_sql("SELECT status")
    assert _normalize_schema_sql("SELECT status\u00a0") != _normalize_schema_sql("SELECT status")
    for whitespace in (" ", "\t", "\n", "\f", "\r"):
        assert _normalize_schema_sql(f"SELECT{whitespace}status") == "select status"

    for invalid in ("SELECT /*", "SELECT 'unterminated", "CREATE TABLE [unterminated"):
        with pytest.raises(MigrationError, match="unterminated"):
            _normalize_schema_sql(invalid)
