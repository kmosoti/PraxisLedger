import concurrent.futures
import sqlite3
import subprocess
import sys
import textwrap
import threading
from contextlib import closing
from pathlib import Path

import pytest

import praxisledger.sqlite_ledger as sqlite_ledger
from praxisledger.ledger import Ledger
from praxisledger.sqlite_ledger import (
    CURRENT_SCHEMA_VERSION,
    MAX_SQLITE_SQL_BYTES,
    MAX_SQLITE_VALUE_BYTES,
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
        assert not hasattr(ledger, "execute")

    assert application_directory.stat().st_mode & 0o777 == 0o700
    assert (application_directory / "ledger.sqlite3").stat().st_mode & 0o777 == 0o600
    with pytest.raises(RuntimeError, match="closed"):
        _ = ledger.schema_version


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

    with pytest.raises(MigrationError, match="schema does not match recorded migration history"):
        SQLiteLedgerRepository.open(forged_database)

    application_directory = tmp_path / "altered"
    with Ledger.open(application_directory):
        pass
    with closing(sqlite3.connect(application_directory / "ledger.sqlite3")) as connection:
        connection.execute("CREATE TABLE unexpected(value TEXT) STRICT")

    with pytest.raises(MigrationError, match="schema does not match recorded migration history"):
        Ledger.open(application_directory)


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
