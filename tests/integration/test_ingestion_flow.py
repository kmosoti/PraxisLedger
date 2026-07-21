import json
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from praxisledger.artifacts import (
    ArtifactCorruptionError,
    ArtifactTooLargeError,
    FilesystemArtifactStore,
)
from praxisledger.ingestion import (
    MAX_JSON_DOCUMENT_BYTES,
    MAX_OBSERVATIONS,
    EvidenceEventRecord,
    IngestionConflictError,
    IngestionPayloadTooLargeError,
    IngestionStorageError,
    IngestionValidationError,
    MissingReferenceError,
    validate_artifact_input,
    validate_event_document,
)
from praxisledger.ledger import Ledger
from praxisledger.sqlite_ledger import SQLiteLedgerRepository

REPO_ROOT = Path(__file__).parents[2]
FIXTURES = REPO_ROOT / "fixtures/ingestion"
CONTRACT_FIXTURES = REPO_ROOT / "fixtures/contracts/valid"


def _load(path: Path) -> dict[str, Any]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _artifact() -> dict[str, Any]:
    return _load(FIXTURES / "artifact-v1.json")


def _event() -> dict[str, Any]:
    return _load(FIXTURES / "evidence-event-v1.json")


def _content() -> bytes:
    return (FIXTURES / "artifact-v1.txt").read_bytes()


def _row_count(database: Path, table: str) -> int:
    assert table in {"artifacts", "evidence_events", "observations", "event_artifacts"}
    with closing(sqlite3.connect(database)) as connection:
        row = connection.execute(f"SELECT count(*) FROM {table}").fetchone()
    assert row is not None
    return int(row[0])


def test_fresh_fixture_ingest_is_idempotent_and_reopens_in_canonical_order(
    tmp_path: Path,
) -> None:
    application = tmp_path / "ledger"
    artifact_document = _artifact()
    event_document = _event()

    with Ledger.open(application) as ledger:
        artifact_created = ledger.ingest_artifact(artifact_document, _content())
        event_created = ledger.ingest_event(event_document)
        artifact_existing = ledger.ingest_artifact(artifact_document, _content())
        event_existing = ledger.ingest_event(event_document)

        assert artifact_created.disposition == "created"
        assert event_created.disposition == "created"
        assert artifact_existing.disposition == "existing"
        assert event_existing.disposition == "existing"
        assert artifact_existing.record == artifact_created.record
        assert event_existing.record == event_created.record
        assert artifact_existing.record_fingerprint == artifact_created.record_fingerprint
        assert event_existing.record_fingerprint == event_created.record_fingerprint
        assert ledger.artifact_store.read(artifact_created.record_id) == _content()

    with Ledger.open(application) as reopened:
        artifact = reopened.repository.read_artifact(artifact_created.record_id)
        event = reopened.repository.read_event("evt_ingestion_fixture")
        assert artifact is not None
        assert event is not None
        assert artifact.as_dict() == artifact_document
        assert [item.observation_id for item in event.observations] == [
            "obs_second_lexically",
            "obs_first_lexically",
        ]
        assert event.source.source_event_id == "artifact-v1"
        assert event.artifact_digests == (artifact_created.record_id,)

    assert _row_count(application / "ledger.sqlite3", "artifacts") == 1
    assert _row_count(application / "ledger.sqlite3", "evidence_events") == 1
    assert _row_count(application / "ledger.sqlite3", "observations") == 2
    assert _row_count(application / "ledger.sqlite3", "event_artifacts") == 1


def test_conflicting_stable_ids_and_invalid_documents_do_not_mutate_visible_state(
    tmp_path: Path,
) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        artifact_receipt = ledger.ingest_artifact(_artifact(), _content())
        event_receipt = ledger.ingest_event(_event())

        conflicting_artifact = _artifact()
        conflicting_artifact["metadata"]["purpose"] = "different metadata"
        with pytest.raises(IngestionConflictError, match="different metadata"):
            ledger.ingest_artifact(conflicting_artifact, _content())

        conflicting_event = _event()
        conflicting_event["observations"][0]["body"] = "Different immutable body."
        with pytest.raises(IngestionConflictError, match="different content"):
            ledger.ingest_event(conflicting_event)

        invalid_artifact = _artifact()
        invalid_artifact["unknown"] = True
        with pytest.raises(IngestionValidationError, match="unknown"):
            ledger.ingest_artifact(invalid_artifact, _content())

        assert (
            ledger.repository.read_artifact(artifact_receipt.record_id) == artifact_receipt.record
        )
        assert ledger.repository.read_event(event_receipt.record_id) == event_receipt.record
        assert ledger.artifact_store.read(artifact_receipt.record_id) == _content()

    assert _row_count(application / "ledger.sqlite3", "artifacts") == 1
    assert _row_count(application / "ledger.sqlite3", "evidence_events") == 1
    assert _row_count(application / "ledger.sqlite3", "observations") == 2


def test_missing_artifact_and_entity_references_leave_no_partial_event(tmp_path: Path) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        with pytest.raises(MissingReferenceError, match="artifact bytes"):
            ledger.ingest_event(_event())
        assert ledger.repository.read_event("evt_ingestion_fixture") is None

        ledger.ingest_artifact(_artifact(), _content())
        entity_event = _event()
        entity_event["observations"][0]["entity_ids"] = ["ent_missing"]
        with pytest.raises(MissingReferenceError, match=r"entities=.*ent_missing"):
            ledger.ingest_event(entity_event)
        assert ledger.repository.read_event("evt_ingestion_fixture") is None

        contract_event = _load(CONTRACT_FIXTURES / "evidence_event.json")
        with pytest.raises(MissingReferenceError):
            ledger.ingest_event(contract_event)
        assert ledger.repository.read_event("evt_bootstrap_report") is None

    assert _row_count(application / "ledger.sqlite3", "evidence_events") == 0
    assert _row_count(application / "ledger.sqlite3", "observations") == 0


def test_event_transaction_rejects_present_noncanonical_artifact_metadata(
    tmp_path: Path,
) -> None:
    application = tmp_path / "noncanonical-reference"
    with Ledger.open(application) as ledger:
        artifact = ledger.ingest_artifact(_artifact(), _content())
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        repository._connection.execute(
            "UPDATE artifacts SET media_type = '' WHERE digest = ?",
            (artifact.record_id,),
        )

        with pytest.raises(IngestionStorageError, match="not canonical v1"):
            ledger.ingest_event(_event())

        assert repository.read_event("evt_ingestion_fixture") is None
        assert not repository._connection.in_transaction

    assert _row_count(application / "ledger.sqlite3", "evidence_events") == 0
    assert _row_count(application / "ledger.sqlite3", "observations") == 0


def test_existing_entities_are_linked_without_synthesis_and_preserve_order(tmp_path: Path) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(_artifact(), _content())

    with closing(sqlite3.connect(application / "ledger.sqlite3")) as connection, connection:
        connection.executemany(
            """
            INSERT INTO entities(entity_id, entity_type, name, first_observed_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                ("ent_zeta", "test.entity", "Zeta", "2026-07-21T00:00:00Z"),
                ("ent_alpha", "test.entity", "Alpha", "2026-07-21T00:00:00Z"),
            ),
        )

    event_document = _event()
    event_document["observations"][0]["entity_ids"] = ["ent_zeta", "ent_alpha"]
    with Ledger.open(application) as ledger:
        receipt = ledger.ingest_event(event_document)
        assert isinstance(receipt.record, EvidenceEventRecord)
        assert receipt.record.observations[0].entity_ids == ("ent_zeta", "ent_alpha")

    with Ledger.open(application) as reopened:
        event = reopened.repository.read_event("evt_ingestion_fixture")
        assert event is not None
        assert event.observations[0].entity_ids == ("ent_zeta", "ent_alpha")


def test_abrupt_exit_after_cas_publish_leaves_only_a_retryable_orphan(tmp_path: Path) -> None:
    application = tmp_path / "cas-crash"
    child = textwrap.dedent(
        """
        import json
        import os
        import sys
        from pathlib import Path

        from praxisledger.ledger import Ledger
        from praxisledger.sqlite_ledger import SQLiteLedgerRepository

        document = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        content = Path(sys.argv[3]).read_bytes()

        def crash_before_metadata(self, record):
            os._exit(23)

        SQLiteLedgerRepository.persist_artifact = crash_before_metadata
        with Ledger.open(sys.argv[1]) as ledger:
            ledger.ingest_artifact(document, content)
        """
    )
    interrupted = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(application),
            str(FIXTURES / "artifact-v1.json"),
            str(FIXTURES / "artifact-v1.txt"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert interrupted.returncode == 23
    assert _row_count(application / "ledger.sqlite3", "artifacts") == 0

    with FilesystemArtifactStore.open(application / "artifacts") as store:
        assert store.read(_artifact()["digest"]) == _content()

    with Ledger.open(application) as ledger:
        recovered = ledger.ingest_artifact(_artifact(), _content())
        assert recovered.disposition == "recovered"
        assert ledger.repository.read_artifact(recovered.record_id) == recovered.record


def test_retry_after_commit_before_response_is_existing(tmp_path: Path) -> None:
    application = tmp_path / "response-crash"
    child = textwrap.dedent(
        """
        import json
        import os
        import sys
        from pathlib import Path

        from praxisledger.ledger import Ledger
        from praxisledger.sqlite_ledger import SQLiteLedgerRepository

        original = SQLiteLedgerRepository.persist_artifact

        def commit_then_crash(self, record):
            original(self, record)
            os._exit(24)

        SQLiteLedgerRepository.persist_artifact = commit_then_crash
        document = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        content = Path(sys.argv[3]).read_bytes()
        with Ledger.open(sys.argv[1]) as ledger:
            ledger.ingest_artifact(document, content)
        """
    )
    interrupted = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(application),
            str(FIXTURES / "artifact-v1.json"),
            str(FIXTURES / "artifact-v1.txt"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert interrupted.returncode == 24
    assert _row_count(application / "ledger.sqlite3", "artifacts") == 1

    with Ledger.open(application) as ledger:
        retried = ledger.ingest_artifact(_artifact(), _content())
        assert retried.disposition == "existing"


def test_missing_cas_bytes_are_repaired_only_by_matching_retry(tmp_path: Path) -> None:
    application = tmp_path / "repair"
    digest = str(_artifact()["digest"])
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(_artifact(), _content())
        store = cast(FilesystemArtifactStore, ledger.artifact_store)
        artifact_path = store.path_for(digest)
    artifact_path.unlink()

    with Ledger.open(application) as ledger:
        recovered = ledger.ingest_artifact(_artifact(), _content())
        assert recovered.disposition == "recovered"
        assert ledger.artifact_store.read(digest) == _content()


def test_abrupt_event_interruption_rolls_back_every_inline_row_and_retries(
    tmp_path: Path,
) -> None:
    application = tmp_path / "event-crash"
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(_artifact(), _content())

    child = textwrap.dedent(
        """
        import json
        import os
        import sys
        from pathlib import Path

        from praxisledger.ledger import Ledger

        document = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        with Ledger.open(sys.argv[1]) as ledger:
            repository = ledger.repository

            def crash_on_first_observation(statement):
                if statement.lstrip().upper().startswith("INSERT INTO OBSERVATIONS"):
                    os._exit(25)

            repository._connection.set_trace_callback(crash_on_first_observation)
            ledger.ingest_event(document)
        """
    )
    interrupted = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(application),
            str(FIXTURES / "evidence-event-v1.json"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert interrupted.returncode == 25
    assert _row_count(application / "ledger.sqlite3", "evidence_events") == 0
    assert _row_count(application / "ledger.sqlite3", "observations") == 0
    assert _row_count(application / "ledger.sqlite3", "event_artifacts") == 0

    with Ledger.open(application) as ledger:
        retried = ledger.ingest_event(_event())
        assert retried.disposition == "created"
        assert isinstance(retried.record, EvidenceEventRecord)
        assert len(retried.record.observations) == 2


def test_ledger_maps_cas_limit_and_corruption_failures_to_ingestion_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = tmp_path / "adapter-errors"
    with Ledger.open(application) as ledger:
        monkeypatch.setattr(
            FilesystemArtifactStore,
            "put",
            lambda _store, _content: (_ for _ in ()).throw(ArtifactTooLargeError("adapter limit")),
        )
        with pytest.raises(IngestionPayloadTooLargeError, match="adapter limit"):
            ledger.ingest_artifact(_artifact(), _content())

        monkeypatch.setattr(
            FilesystemArtifactStore,
            "put",
            lambda _store, _content: (_ for _ in ()).throw(ArtifactCorruptionError("corrupt CAS")),
        )
        with pytest.raises(IngestionStorageError, match="publish or verify"):
            ledger.ingest_artifact(_artifact(), _content())

    monkeypatch.undo()
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(_artifact(), _content())
        monkeypatch.setattr(
            FilesystemArtifactStore,
            "read",
            lambda _store, _digest: (_ for _ in ()).throw(
                ArtifactCorruptionError("corrupt reference")
            ),
        )
        with pytest.raises(IngestionStorageError, match="verify referenced"):
            ledger.ingest_event(_event())


def test_repository_rejects_invalid_types_and_rolls_back_unexpected_sqlite_failures(
    tmp_path: Path,
) -> None:
    application = tmp_path / "repository-errors"
    artifact_record = validate_artifact_input(_artifact(), _content())
    event_record = validate_event_document(_event())
    with Ledger.open(application) as ledger:
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        with pytest.raises(TypeError, match="ArtifactRecord"):
            repository.persist_artifact(cast(Any, object()))
        with pytest.raises(TypeError, match="EvidenceEventRecord"):
            repository.persist_event(cast(Any, object()))

        repository._connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        repository._connection.execute(
            """
            CREATE TRIGGER reject_artifact_insert
            BEFORE INSERT ON artifacts
            BEGIN
                SELECT RAISE(ABORT, 'simulated artifact failure');
            END
            """
        )
        with pytest.raises(IngestionStorageError, match="persist artifact metadata"):
            repository.persist_artifact(artifact_record)
        assert repository.read_artifact(artifact_record.digest) is None
        repository._connection.execute("DROP TRIGGER reject_artifact_insert")

        repository.persist_artifact(artifact_record)
        repository._connection.execute(
            """
            CREATE TRIGGER reject_observation_insert
            BEFORE INSERT ON observations
            BEGIN
                SELECT RAISE(ABORT, 'simulated observation failure');
            END
            """
        )
        with pytest.raises(IngestionStorageError, match="persist evidence event"):
            repository.persist_event(event_record)
        assert repository.read_event(event_record.event_id) is None


def test_untrusted_stored_json_is_rejected_instead_of_becoming_canonical(
    tmp_path: Path,
) -> None:
    application = tmp_path / "stored-json"
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(_artifact(), _content())
        ledger.ingest_event(_event())
        repository = cast(SQLiteLedgerRepository, ledger.repository)

        repository._connection.execute(
            "UPDATE artifacts SET metadata_json = ? WHERE digest = ?",
            ('{"duplicate":1,"duplicate":2}', str(_artifact()["digest"])),
        )
        with pytest.raises(IngestionStorageError, match="duplicate object key"):
            repository.read_artifact(str(_artifact()["digest"]))

        repository._connection.execute(
            "UPDATE evidence_events SET source_json = ? WHERE event_id = ?",
            ("[]", "evt_ingestion_fixture"),
        )
        with pytest.raises(IngestionStorageError, match="JSON object"):
            repository.read_event("evt_ingestion_fixture")


def test_untrusted_stored_json_is_byte_bounded_before_parsing(tmp_path: Path) -> None:
    application = tmp_path / "stored-json-limit"
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(_artifact(), _content())
        ledger.ingest_event(_event())
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        oversized_json = json.dumps({"padding": "x" * MAX_JSON_DOCUMENT_BYTES})

        repository._connection.execute(
            "UPDATE evidence_events SET metadata_json = ? WHERE event_id = ?",
            (oversized_json, "evt_ingestion_fixture"),
        )

        with pytest.raises(IngestionStorageError, match="aggregate bytes"):
            repository.read_event("evt_ingestion_fixture")
        assert not repository._connection.in_transaction


def test_untrusted_stored_relationship_counts_are_rejected_before_reconstruction(
    tmp_path: Path,
) -> None:
    application = tmp_path / "stored-relationship-limit"
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(_artifact(), _content())
        ledger.ingest_event(_event())
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        repository._connection.execute("BEGIN IMMEDIATE")
        repository._connection.executemany(
            """
            INSERT INTO observations(event_id, observation_id, kind, body, ordinal)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                (
                    "evt_ingestion_fixture",
                    f"obs_untrusted_{index:04d}",
                    "test.value",
                    "bounded body",
                    index + 2,
                )
                for index in range(MAX_OBSERVATIONS - 1)
            ),
        )
        repository._connection.execute("COMMIT")

        with pytest.raises(IngestionStorageError, match="more than 1000 observations"):
            repository.read_event("evt_ingestion_fixture")
        assert not repository._connection.in_transaction


def test_untrusted_stored_total_references_are_limit_plus_one_bounded(
    tmp_path: Path,
) -> None:
    application = tmp_path / "stored-reference-limit"
    with Ledger.open(application) as ledger:
        ledger.ingest_artifact(_artifact(), _content())
        ledger.ingest_event(_event())
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        observation_ids = [
            "obs_second_lexically",
            "obs_first_lexically",
            *(f"obs_reference_{index:02d}" for index in range(8)),
        ]
        repository._connection.execute("BEGIN IMMEDIATE")
        repository._connection.executemany(
            """
            INSERT INTO observations(event_id, observation_id, kind, body, ordinal)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                (
                    "evt_ingestion_fixture",
                    observation_id,
                    "test.value",
                    "bounded body",
                    ordinal,
                )
                for ordinal, observation_id in enumerate(observation_ids[2:], start=2)
            ),
        )
        repository._connection.executemany(
            """
            INSERT INTO entities(entity_id, entity_type, name, first_observed_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                (
                    f"ent_reference_{index:05d}",
                    "test.entity",
                    "Bounded entity",
                    "2026-07-21T00:00:00Z",
                )
                for index in range(10_000)
            ),
        )
        repository._connection.executemany(
            """
            INSERT INTO observation_entities(event_id, observation_id, entity_id, ordinal)
            VALUES (?, ?, ?, ?)
            """,
            (
                (
                    "evt_ingestion_fixture",
                    observation_ids[index // 1_000],
                    f"ent_reference_{index:05d}",
                    index % 1_000,
                )
                for index in range(10_000)
            ),
        )
        repository._connection.execute("COMMIT")

        with pytest.raises(IngestionStorageError, match="more than 10000 total references"):
            repository.read_event("evt_ingestion_fixture")
        assert not repository._connection.in_transaction
