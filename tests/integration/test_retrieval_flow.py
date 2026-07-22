import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from praxisledger.ledger import Ledger
from praxisledger.retrieval import (
    ExactSelector,
    LexicalIndexEntry,
    LexicalSource,
    RetrievalFilters,
    RetrievalRequest,
    RetrievalResourceLimitError,
    RetrievalRevisionMismatchError,
    RetrievalStorageError,
    SourceMetadata,
    StaleIndexError,
    content_digest,
)
from praxisledger.sqlite_ledger import (
    SQLiteLedgerRepository,
    _bounded_exact_content,
    _lexical_matches,
    _stored_json_value,
    _sum_blob_bytes,
)

REPO_ROOT = Path(__file__).parents[2]
INGESTION_FIXTURES = REPO_ROOT / "fixtures/ingestion"
RETRIEVAL_FIXTURES = REPO_ROOT / "fixtures/retrieval"


def _load(path: Path) -> dict[str, Any]:
    value: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _ingest_fixture(ledger: Ledger) -> None:
    ledger.ingest_artifact(
        _load(INGESTION_FIXTURES / "artifact-v1.json"),
        (INGESTION_FIXTURES / "artifact-v1.txt").read_bytes(),
    )
    ledger.ingest_event(_load(INGESTION_FIXTURES / "evidence-event-v1.json"))


def test_rebuild_exact_and_literal_lexical_retrieval_are_reproducible(
    tmp_path: Path,
) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        _ingest_fixture(ledger)
        revision = ledger.ledger_revision()
        first_index = ledger.rebuild_index()

        assert first_index.ledger_revision == revision
        assert first_index.entry_count == 3
        assert ledger.ledger_revision() == revision
        exact = ledger.retrieve(_load(RETRIEVAL_FIXTURES / "exact-request-v1.json"))
        lexical = ledger.retrieve(_load(RETRIEVAL_FIXTURES / "lexical-request-v1.json"))

        assert [hit.source_ref for hit in exact.hits] == [
            "event:evt_ingestion_fixture",
            "observation:evt_ingestion_fixture:obs_second_lexically",
        ]
        assert [hit.stages for hit in exact.hits] == [("exact",), ("exact",)]
        assert len(lexical.hits) == 1
        assert lexical.hits[0].source_ref == (
            "observation:evt_ingestion_fixture:obs_second_lexically#chunk=0"
        )
        assert lexical.hits[0].signals[0][0] == "fts5_bm25"
        assert lexical.hits[0].citations == (
            "observation:evt_ingestion_fixture:obs_second_lexically",
        )

        second_index = ledger.rebuild_index()
        second_lexical = ledger.retrieve(_load(RETRIEVAL_FIXTURES / "lexical-request-v1.json"))
        assert second_index == first_index
        assert second_lexical.as_dict() == lexical.as_dict()

        repository = cast(SQLiteLedgerRepository, ledger.repository)
        columns = {
            str(row[1])
            for row in repository._connection.execute(
                "PRAGMA table_info(lexical_sources)"
            ).fetchall()
        }
        fts_sql = str(
            repository._connection.execute(
                "SELECT sql FROM sqlite_schema WHERE name = 'lexical_fts'"
            ).fetchone()[0]
        )
        assert "content" not in columns
        assert "content=''" in fts_sql

    with Ledger.open(application) as reopened:
        assert reopened.ledger_revision() == revision
        assert (
            reopened.retrieve(_load(RETRIEVAL_FIXTURES / "lexical-request-v1.json")).as_dict()
            == lexical.as_dict()
        )


def test_lexical_ties_use_numeric_chunk_ordinals(tmp_path: Path) -> None:
    content = ("needle " + "x" * (2_048 - len("needle "))) * 12
    document = _load(INGESTION_FIXTURES / "artifact-v1.json")
    digest = f"sha256:{hashlib.sha256(content.encode()).hexdigest()}"
    document["digest"] = digest
    document["original_byte_size"] = len(content)
    document["stored_byte_size"] = len(content)

    with Ledger.open(tmp_path / "ledger") as ledger:
        ledger.ingest_artifact(document, content.encode())
        ledger.rebuild_index()
        result = ledger.retrieve(
            {
                "schema_version": "praxisledger.retrieval_request/v1",
                "request_id": "ret_numeric_chunk_order",
                "lexical": {"match": "all", "terms": ["needle"]},
                "filters": {"media_types": ["text/plain"]},
                "limit": 100,
            }
        )

    assert [hit.chunk_ordinal for hit in result.hits] == list(range(12))


def test_filters_no_result_and_injection_shaped_literals_are_data(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        ledger.rebuild_index()

        term_request = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_artifact_term",
            "lexical": {"match": "all", "terms": ["PraxisLedger"]},
            "filters": {"media_types": ["text/plain"]},
            "limit": 10,
        }
        artifact = ledger.retrieve(term_request)
        assert [hit.source_kind for hit in artifact.hits] == ["artifact"]

        wrong_type = dict(term_request)
        wrong_type["request_id"] = "ret_wrong_type"
        wrong_type["filters"] = {"observation_kinds": ["document.content"]}
        assert ledger.retrieve(wrong_type).hits == ()

        phrase_any = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_phrase_any",
            "lexical": {
                "match": "any",
                "phrases": ["caller observation order", "no such literal"],
            },
            "limit": 10,
        }
        assert len(ledger.retrieve(phrase_any).hits) == 1

        injection = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_injection_shape",
            "lexical": {
                "match": "any",
                "phrases": ['caller" OR *', "lexical_fts:fixture NEAR order"],
            },
            "limit": 100,
        }
        assert ledger.retrieve(injection).hits == ()
        assert ledger.integrity_check() == ("ok",)


def test_lexical_execution_budget_interrupts_before_partial_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        ledger.rebuild_index()
        request = _load(RETRIEVAL_FIXTURES / "lexical-request-v1.json")
        monkeypatch.setattr("praxisledger.sqlite_ledger.FTS_PROGRESS_INTERVAL", 1)
        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_FTS_PROGRESS_CALLBACKS", 0)
        with pytest.raises(RetrievalResourceLimitError, match="instruction budget"):
            ledger.retrieve(request)

        monkeypatch.setattr("praxisledger.sqlite_ledger.FTS_PROGRESS_INTERVAL", 1_000)
        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_FTS_PROGRESS_CALLBACKS", 1_000)
        assert ledger.retrieve(request).hits


def test_stale_index_and_named_revision_fail_closed_while_exact_lookup_remains_available(
    tmp_path: Path,
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        lexical_request = _load(RETRIEVAL_FIXTURES / "lexical-request-v1.json")
        with pytest.raises(StaleIndexError, match="has not been built"):
            ledger.retrieve(lexical_request)

        old_revision = ledger.rebuild_index().ledger_revision
        additional = _load(INGESTION_FIXTURES / "evidence-event-v1.json")
        additional["event_id"] = "evt_after_index"
        additional["source"]["source_event_id"] = "after-index"
        additional["observations"][0]["body"] = "New evidence changes the ledger revision."
        ledger.ingest_event(additional)
        new_revision = ledger.ledger_revision()
        assert new_revision != old_revision

        with pytest.raises(StaleIndexError, match="current ledger"):
            ledger.retrieve(lexical_request)

        exact_request = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_new_event_exact",
            "exact": [{"kind": "event", "id": "evt_after_index"}],
            "limit": 1,
        }
        assert ledger.retrieve(exact_request).hits[0].source_id == "evt_after_index"

        exact_request["ledger_revision"] = old_revision
        with pytest.raises(RetrievalRevisionMismatchError, match="not current"):
            ledger.retrieve(exact_request)


def test_exact_lookup_covers_all_supported_identity_kinds(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        connection = repository._connection
        with connection:
            connection.executemany(
                """
                INSERT INTO entities(
                    entity_id, entity_type, name, first_observed_at, attributes_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    (
                        "ent_source",
                        "software.repository",
                        "Source",
                        "2026-07-21T19:00:00Z",
                        '{"role":"source"}',
                    ),
                    (
                        "ent_target",
                        "software.system",
                        "Target",
                        "2026-07-21T19:00:00Z",
                        "{}",
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO entity_aliases(entity_id, alias, ordinal) VALUES (?, ?, ?)",
                ("ent_source", "source-alias", 0),
            )
            connection.executemany(
                """
                INSERT INTO graph_edges(
                    edge_id, source_entity_id, target_entity_id, relation_type, valid_from,
                    valid_until, confidence, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        "edge_source_targets",
                        "ent_source",
                        "ent_target",
                        "connects.to",
                        "2026-07-21T19:00:00Z",
                        "2026-07-22T19:00:00Z",
                        1.0,
                        "active",
                    ),
                    (
                        "edge_source_targets_old",
                        "ent_source",
                        "ent_target",
                        "connects.to",
                        "2026-07-20T19:00:00Z",
                        "2026-07-21T19:00:00Z",
                        0.5,
                        "superseded",
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO edge_supersessions(edge_id, superseded_edge_id) VALUES (?, ?)",
                ("edge_source_targets", "edge_source_targets_old"),
            )
            connection.executemany(
                """
                INSERT INTO claims(
                    claim_id, subject_entity_id, predicate, object_kind, object_entity_id,
                    object_json, valid_from, valid_until, confidence, status, derived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        "claim_source_ready",
                        "ent_source",
                        "capability.is_ready",
                        "value",
                        None,
                        "true",
                        "2026-07-21T19:00:00Z",
                        "2026-07-22T19:00:00Z",
                        0.9,
                        "accepted",
                        "2026-07-21T19:00:02Z",
                    ),
                    (
                        "claim_source_targets",
                        "ent_source",
                        "capability.targets",
                        "entity",
                        "ent_target",
                        None,
                        "2026-07-21T19:00:00Z",
                        None,
                        0.8,
                        "candidate",
                        "2026-07-21T19:00:03Z",
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO claim_supersessions(claim_id, superseded_claim_id) VALUES (?, ?)",
                ("claim_source_ready", "claim_source_targets"),
            )
            connection.executemany(
                """
                INSERT INTO evidence_links(
                    subject_kind, subject_id, event_id, observation_id, ordinal
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    (
                        "entity",
                        "ent_source",
                        "evt_ingestion_fixture",
                        "obs_second_lexically",
                        0,
                    ),
                    (
                        "edge",
                        "edge_source_targets",
                        "evt_ingestion_fixture",
                        "obs_second_lexically",
                        0,
                    ),
                    (
                        "claim",
                        "claim_source_ready",
                        "evt_ingestion_fixture",
                        "obs_first_lexically",
                        0,
                    ),
                ),
            )

        artifact_digest = str(_load(INGESTION_FIXTURES / "artifact-v1.json")["digest"])
        request = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_all_exact_kinds",
            "exact": [
                {"kind": "artifact", "id": artifact_digest},
                {"kind": "event", "id": "evt_ingestion_fixture"},
                {
                    "kind": "observation",
                    "event_id": "evt_ingestion_fixture",
                    "id": "obs_second_lexically",
                },
                {"kind": "entity", "id": "ent_source"},
                {"kind": "entity", "id": "ent_target"},
                {"kind": "edge", "id": "edge_source_targets"},
                {"kind": "claim", "id": "claim_source_ready"},
                {"kind": "claim", "id": "claim_source_targets"},
            ],
            "limit": 10,
        }
        result = ledger.retrieve(request)
        assert {hit.source_kind for hit in result.hits} == {
            "artifact",
            "event",
            "observation",
            "entity",
            "edge",
            "claim",
        }
        assert [hit.source_ref for hit in result.hits] == sorted(
            hit.source_ref for hit in result.hits
        )
        entity_source = next(hit for hit in result.hits if hit.source_id == "ent_source")
        assert entity_source.citations == (
            "observation:evt_ingestion_fixture:obs_second_lexically",
        )
        claim_value = next(hit for hit in result.hits if hit.source_id == "claim_source_ready")
        assert json.loads(claim_value.content)["object"] == {"value": True}
        claim_entity = next(hit for hit in result.hits if hit.source_id == "claim_source_targets")
        assert json.loads(claim_entity.content)["object"] == {"entity_id": "ent_target"}
        assert claim_entity.citations == ("claim:claim_source_targets",)
        edge = next(hit for hit in result.hits if hit.source_kind == "edge")
        assert json.loads(edge.content)["supersedes_edge_ids"] == ["edge_source_targets_old"]


def test_failed_rebuild_rolls_back_to_last_valid_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        first = ledger.rebuild_index()
        request = _load(RETRIEVAL_FIXTURES / "lexical-request-v1.json")
        expected = ledger.retrieve(request).as_dict()
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        repository._connection.execute(
            """
            CREATE TRIGGER reject_lexical_rebuild
            BEFORE INSERT ON lexical_sources
            BEGIN
                SELECT RAISE(ABORT, 'injected rebuild failure');
            END
            """
        )
        try:
            with pytest.raises(RetrievalStorageError, match="atomically rebuild"):
                ledger.rebuild_index()
        finally:
            repository._connection.execute("DROP TRIGGER reject_lexical_rebuild")

        state = repository.lexical_index_state()
        assert state is not None
        assert state.ledger_revision == first.ledger_revision
        assert state.entry_count == first.entry_count
        assert state.index_fingerprint == first.index_fingerprint
        assert ledger.retrieve(request).as_dict() == expected
        assert ledger.integrity_check() == ("ok",)

        def fail_seal_preparation(entries: object) -> str:
            raise RetrievalStorageError("injected seal-preparation failure")

        monkeypatch.setattr(
            "praxisledger.sqlite_ledger._expected_fts_state_fingerprint",
            fail_seal_preparation,
        )
        with pytest.raises(RetrievalStorageError, match="seal-preparation failure"):
            ledger.rebuild_index()
        assert repository.lexical_index_state() == state
        assert ledger.retrieve(request).as_dict() == expected


def test_corrupt_derived_mapping_fails_closed_and_rebuild_repairs_it(tmp_path: Path) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        _ingest_fixture(ledger)
        ledger.rebuild_index()
        request = _load(RETRIEVAL_FIXTURES / "lexical-request-v1.json")
        expected = ledger.retrieve(request).as_dict()
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        repository._connection.execute(
            """UPDATE lexical_sources SET content_digest = ?
               WHERE source_kind = 'observation' AND source_id = 'obs_second_lexically'""",
            ("sha256:" + "0" * 64,),
        )
        with pytest.raises(RetrievalStorageError, match=r"fingerprint|canonical evidence"):
            ledger.retrieve(request)

        ledger.rebuild_index()
        assert ledger.retrieve(request).as_dict() == expected


def test_ledger_revision_ignores_only_derived_index_state(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        empty_revision = ledger.ledger_revision()
        empty_index = ledger.rebuild_index()
        assert ledger.ledger_revision() == empty_revision
        assert empty_index.entry_count == 0

        _ingest_fixture(ledger)
        evidence_revision = ledger.ledger_revision()
        assert evidence_revision != empty_revision
        ledger.rebuild_index()
        assert ledger.ledger_revision() == evidence_revision

        repository = cast(SQLiteLedgerRepository, ledger.repository)
        repository._connection.execute(
            "UPDATE lexical_index_state SET index_fingerprint = ? WHERE singleton = 1",
            ("sha256:" + "9" * 64,),
        )
        assert ledger.ledger_revision() == evidence_revision
        with pytest.raises(RetrievalStorageError, match="fingerprint"):
            ledger.retrieve(_load(RETRIEVAL_FIXTURES / "lexical-request-v1.json"))
        ledger.rebuild_index()
        assert ledger.ledger_revision() == evidence_revision

    with closing(sqlite3.connect(tmp_path / "ledger" / "ledger.sqlite3")) as connection:
        assert connection.execute("SELECT count(*) FROM evidence_events").fetchone() == (1,)


def test_checked_in_markdown_projection_is_byte_exact(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        revision = ledger.ledger_revision()
        output = tmp_path / "evidence.md"
        receipt = ledger.project_markdown(revision, output)

    expected = (RETRIEVAL_FIXTURES / "expected-evidence-v1.md").read_bytes()
    assert output.read_bytes() == expected
    assert receipt.ledger_revision == (
        "sha256:d0e4785f10b17ab0535fa8ddab61eab08dc9d54c23a4e6fad12d3622982c1956"
    )
    assert receipt.content_digest == (
        "sha256:4834b08534c06117c42cc67cced17dddbdc5d8a55f3e06e4d670d35a1b122c20"
    )


def test_rebuild_enforces_entry_and_text_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        monkeypatch.setattr("praxisledger.ledger.MAX_INDEX_TEXT_BYTES", 1)
        with pytest.raises(RetrievalResourceLimitError, match="source text exceeds"):
            ledger.rebuild_index()

        monkeypatch.setattr("praxisledger.ledger.MAX_INDEX_TEXT_BYTES", 16 * 1024 * 1024)
        monkeypatch.setattr("praxisledger.ledger.MAX_INDEX_ENTRIES", 0)
        with pytest.raises(RetrievalResourceLimitError, match="more than 0 entries"):
            ledger.rebuild_index()


def test_rebuild_skips_binary_artifacts_and_fails_on_missing_text_bytes(
    tmp_path: Path,
) -> None:
    binary_content = b"\x00\xffbinary"
    binary_document = _load(INGESTION_FIXTURES / "artifact-v1.json")
    binary_document["digest"] = f"sha256:{hashlib.sha256(binary_content).hexdigest()}"
    binary_document["media_type"] = "application/octet-stream"
    binary_document["original_byte_size"] = len(binary_content)
    binary_document["stored_byte_size"] = len(binary_content)

    with Ledger.open(tmp_path / "binary-ledger") as ledger:
        ledger.ingest_artifact(binary_document, binary_content)
        assert ledger.rebuild_index().entry_count == 0

    with Ledger.open(tmp_path / "missing-text-ledger") as ledger:
        receipt = ledger.ingest_artifact(
            _load(INGESTION_FIXTURES / "artifact-v1.json"),
            (INGESTION_FIXTURES / "artifact-v1.txt").read_bytes(),
        )
        store_path = cast(Any, ledger.artifact_store).path_for(receipt.record_id)
        store_path.unlink()
        with pytest.raises(RetrievalStorageError, match="read text artifact"):
            ledger.rebuild_index()


def test_canonical_chunk_resolution_rejects_missing_and_mismatched_sources(
    tmp_path: Path,
) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        _ingest_fixture(ledger)
        artifact_digest = str(_load(INGESTION_FIXTURES / "artifact-v1.json")["digest"])

        def artifact_source(source_id: str) -> LexicalSource:
            return LexicalSource(
                source_ref=f"artifact:{source_id}#chunk=0",
                source_kind="artifact",
                source_id=source_id,
                event_id=None,
                chunk_ordinal=0,
                content_digest="sha256:" + "0" * 64,
                metadata=SourceMetadata(media_type="text/plain"),
            )

        with pytest.raises(RetrievalStorageError, match="missing or no longer textual"):
            ledger._resolve_lexical_content(artifact_source("sha256:" + "0" * 64))

        with pytest.raises(RetrievalStorageError, match="digest does not match"):
            ledger._resolve_lexical_content(artifact_source(artifact_digest))

        store_path = cast(Any, ledger.artifact_store).path_for(artifact_digest)
        store_path.unlink()
        with pytest.raises(RetrievalStorageError, match="could not resolve indexed artifact"):
            ledger._resolve_lexical_content(artifact_source(artifact_digest))

        no_event_id = LexicalSource(
            source_ref="observation:None:obs_missing#chunk=0",
            source_kind="observation",
            source_id="obs_missing",
            event_id=None,
            chunk_ordinal=0,
            content_digest="sha256:" + "0" * 64,
            metadata=SourceMetadata(event_type="test.event", observation_kind="test.observation"),
        )
        with pytest.raises(RetrievalStorageError, match="lost its event ID"):
            ledger._resolve_lexical_content(no_event_id)

        missing_event = LexicalSource(
            source_ref="observation:evt_missing:obs_missing#chunk=0",
            source_kind="observation",
            source_id="obs_missing",
            event_id="evt_missing",
            chunk_ordinal=0,
            content_digest="sha256:" + "0" * 64,
            metadata=SourceMetadata(event_type="test.event", observation_kind="test.observation"),
        )
        with pytest.raises(RetrievalStorageError, match="event source is missing"):
            ledger._resolve_lexical_content(missing_event)

        missing_observation = LexicalSource(
            source_ref="observation:evt_ingestion_fixture:obs_missing#chunk=0",
            source_kind="observation",
            source_id="obs_missing",
            event_id="evt_ingestion_fixture",
            chunk_ordinal=0,
            content_digest="sha256:" + "0" * 64,
            metadata=SourceMetadata(
                event_type="document.ingested", observation_kind="test.observation"
            ),
        )
        with pytest.raises(RetrievalStorageError, match="observation source is missing"):
            ledger._resolve_lexical_content(missing_observation)


def test_exact_missing_identities_and_filters_return_no_synthesized_records(
    tmp_path: Path,
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        request = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_missing_all_kinds",
            "exact": [
                {"kind": "artifact", "id": "sha256:" + "0" * 64},
                {"kind": "event", "id": "evt_missing"},
                {
                    "kind": "observation",
                    "event_id": "evt_missing",
                    "id": "obs_missing",
                },
                {"kind": "entity", "id": "ent_missing"},
                {"kind": "edge", "id": "edge_missing"},
                {"kind": "claim", "id": "claim_missing"},
            ],
            "limit": 10,
        }
        assert ledger.retrieve(request).hits == ()

        missing_observation = dict(request)
        missing_observation["request_id"] = "ret_missing_observation"
        missing_observation["exact"] = [
            {
                "kind": "observation",
                "event_id": "evt_ingestion_fixture",
                "id": "obs_missing",
            }
        ]
        assert ledger.retrieve(missing_observation).hits == ()

        filtered = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_filtered_exact",
            "exact": [{"kind": "event", "id": "evt_ingestion_fixture"}],
            "filters": {"media_types": ["text/plain"]},
            "limit": 10,
        }
        assert ledger.retrieve(filtered).hits == ()

        repository = cast(SQLiteLedgerRepository, ledger.repository)
        invalid_composite = RetrievalRequest(
            request_id="ret_invalid_composite",
            exact=(ExactSelector("observation", "obs_missing", None),),
            lexical=None,
            filters=RetrievalFilters(),
            limit=1,
        )
        with pytest.raises(RetrievalStorageError, match="lost its event ID"):
            repository.retrieve_records(invalid_composite, None)
        with pytest.raises(TypeError, match="RetrievalRequest"):
            repository.retrieve_records(cast(Any, {}), None)

        lexical_without_compilation = RetrievalRequest(
            request_id="ret_no_compilation",
            exact=(),
            lexical=cast(Any, object()),
            filters=RetrievalFilters(),
            limit=1,
        )
        with pytest.raises(RetrievalStorageError, match="no compiled query"):
            repository.retrieve_records(lexical_without_compilation, None)


def test_sqlite_index_adapter_rejects_noncanonical_rebuild_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        revision = ledger.ledger_revision()

        def entry(number: int, content: str = "alpha") -> LexicalIndexEntry:
            digest = f"sha256:{number:064x}"
            return LexicalIndexEntry(
                source=LexicalSource(
                    source_ref=f"artifact:{digest}#chunk=0",
                    source_kind="artifact",
                    source_id=digest,
                    event_id=None,
                    chunk_ordinal=0,
                    content_digest=content_digest(content),
                    metadata=SourceMetadata(media_type="text/plain"),
                ),
                content=content,
            )

        first = entry(1)
        second = entry(2)
        with pytest.raises(RetrievalResourceLimitError, match="more than"):
            repository.replace_lexical_index([first] * 10_001, revision)
        with pytest.raises(RetrievalStorageError, match="stable source order"):
            repository.replace_lexical_index([second, first], revision)
        with pytest.raises(RetrievalStorageError, match="must be unique"):
            repository.replace_lexical_index([first, first], revision)

        invalid_identity = LexicalIndexEntry(
            source=LexicalSource(
                source_ref="artifact:wrong#chunk=0",
                source_kind="artifact",
                source_id="sha256:" + "3" * 64,
                event_id="evt_not_allowed",
                chunk_ordinal=0,
                content_digest=content_digest("alpha"),
                metadata=SourceMetadata(media_type="text/plain"),
            ),
            content="alpha",
        )
        with pytest.raises(RetrievalStorageError, match="identity is not canonical"):
            repository.replace_lexical_index([invalid_identity], revision)

        invalid_unicode = LexicalIndexEntry(first.source, "\ud800")
        with pytest.raises(RetrievalStorageError, match="not valid UTF-8"):
            repository.replace_lexical_index([invalid_unicode], revision)

        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_INDEX_TEXT_BYTES", 1)
        with pytest.raises(RetrievalResourceLimitError, match="source text exceeds"):
            repository.replace_lexical_index([first], revision)
        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_INDEX_TEXT_BYTES", 16 * 1024 * 1024)

        empty = LexicalIndexEntry(first.source, " ")
        with pytest.raises(RetrievalStorageError, match="content digest mismatch"):
            repository.replace_lexical_index([empty], revision)
        mismatched = LexicalIndexEntry(first.source, "different")
        with pytest.raises(RetrievalStorageError, match="content digest mismatch"):
            repository.replace_lexical_index([mismatched], revision)
        with pytest.raises(RetrievalRevisionMismatchError, match="ledger changed"):
            repository.replace_lexical_index([first], "sha256:" + "9" * 64)


def test_sqlite_derived_state_validation_detects_count_identity_and_fts_drift(
    tmp_path: Path,
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        ledger.rebuild_index()
        request = _load(RETRIEVAL_FIXTURES / "lexical-request-v1.json")
        repository = cast(SQLiteLedgerRepository, ledger.repository)

        repository._connection.execute(
            "UPDATE lexical_index_state SET entry_count = 10001 WHERE singleton = 1"
        )
        with pytest.raises(RetrievalStorageError, match="invalid entry count"):
            ledger.retrieve(request)
        ledger.rebuild_index()

        repository._connection.execute("DELETE FROM lexical_sources WHERE row_id = 1")
        with pytest.raises(RetrievalStorageError, match="mapping count"):
            ledger.retrieve(request)
        ledger.rebuild_index()

        repository._connection.execute("UPDATE lexical_sources SET row_id = 4 WHERE row_id = 3")
        with pytest.raises(RetrievalStorageError, match="not contiguous"):
            ledger.retrieve(request)
        ledger.rebuild_index()

        repository._connection.execute(
            "UPDATE lexical_sources SET source_ref = 'artifact:not-canonical#chunk=0' "
            "WHERE row_id = 1"
        )
        with pytest.raises(RetrievalStorageError, match="mapping is not canonical"):
            ledger.retrieve(request)
        ledger.rebuild_index()

        repository._connection.execute("INSERT INTO lexical_fts(lexical_fts) VALUES ('delete-all')")
        with pytest.raises(RetrievalStorageError, match="FTS5 row count"):
            ledger.retrieve(request)

        receipt = ledger.rebuild_index()
        repository._connection.execute("INSERT INTO lexical_fts(lexical_fts) VALUES ('delete-all')")
        repository._connection.executemany(
            "INSERT INTO lexical_fts(rowid, content) VALUES (?, 'unrelated-token')",
            ((row_id,) for row_id in range(1, receipt.entry_count + 1)),
        )
        count_row = repository._connection.execute("SELECT count(*) FROM lexical_fts").fetchone()
        assert count_row is not None
        assert count_row[0] == receipt.entry_count
        with pytest.raises(RetrievalStorageError, match="token state fingerprint"):
            ledger.retrieve(request)
        ledger.rebuild_index()
        assert ledger.retrieve(request).hits


def test_canonical_snapshot_bounds_nested_rows_before_event_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        revision = ledger.ledger_revision()

        def unexpected_materialization(*args: object, **kwargs: object) -> None:
            raise AssertionError("event materialized before aggregate preflight")

        monkeypatch.setattr("praxisledger.sqlite_ledger._select_event", unexpected_materialization)
        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_LEDGER_RECORDS", 2)
        with pytest.raises(RetrievalResourceLimitError, match="canonical ledger state"):
            repository.evidence_snapshot()
        with pytest.raises(RetrievalResourceLimitError, match="canonical ledger state"):
            ledger.rebuild_index()
        with pytest.raises(RetrievalResourceLimitError, match="canonical ledger state"):
            ledger.project_markdown(revision, tmp_path / "oversized.md")
        assert not (tmp_path / "oversized.md").exists()


def test_revision_and_index_mapping_bytes_are_preflighted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_fixture(ledger)
        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_LEDGER_BYTES", 64)
        with pytest.raises(RetrievalResourceLimitError, match="canonical ledger state"):
            ledger.ledger_revision()

        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_LEDGER_BYTES", 16 * 1024 * 1024)
        ledger.rebuild_index()
        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_INDEX_MAPPING_BYTES", 64)
        with pytest.raises(RetrievalResourceLimitError, match="lexical index mappings"):
            ledger.retrieve(_load(RETRIEVAL_FIXTURES / "lexical-request-v1.json"))


def test_serialized_revision_overflow_preserves_resource_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        repository._connection.execute(
            """
            INSERT INTO entities(entity_id, entity_type, name, first_observed_at, attributes_json)
            VALUES ('ent_escaped', 'test.entity', 'Escaped', '2026-07-21T00:00:00Z', '{}')
            """
        )
        repository._connection.execute(
            "INSERT INTO entity_aliases(entity_id, alias, ordinal) VALUES (?, ?, 0)",
            ("ent_escaped", "\x01" * 200),
        )
        monkeypatch.setattr("praxisledger.sqlite_ledger.MAX_LEDGER_BYTES", 500)

        with pytest.raises(RetrievalResourceLimitError, match="serialized bytes") as raised:
            ledger.ledger_revision()
        assert raised.value.code == "resource_limit"


def test_exact_related_rows_are_size_checked_before_bulk_fetch(tmp_path: Path) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        repository._connection.execute(
            """
            INSERT INTO entities(entity_id, entity_type, name, first_observed_at, attributes_json)
            VALUES ('ent_oversized', 'test.entity', 'Oversized', '2026-07-21T00:00:00Z', '{}')
            """
        )
        repository._connection.execute(
            "INSERT INTO entity_aliases(entity_id, alias, ordinal) VALUES (?, ?, 0)",
            ("ent_oversized", "x" * (1024 * 1024 + 1)),
        )
        request = {
            "schema_version": "praxisledger.retrieval_request/v1",
            "request_id": "ret_oversized_alias",
            "exact": [{"kind": "entity", "id": "ent_oversized"}],
            "limit": 1,
        }
        with pytest.raises(RetrievalResourceLimitError, match="entity ent_oversized aliases"):
            ledger.retrieve(request)


def test_sqlite_retrieval_helpers_bound_stored_values_and_map_fts_errors() -> None:
    with pytest.raises(RetrievalStorageError, match="not bounded byte text"):
        _sum_blob_bytes(["text"], "value")
    with pytest.raises(RetrievalResourceLimitError, match="aggregate bytes"):
        _sum_blob_bytes([b"x" * (1024 * 1024 + 1)], "value")
    with pytest.raises(RetrievalStorageError, match="not bounded JSON bytes"):
        _stored_json_value("true", "value")
    with pytest.raises(RetrievalStorageError, match="canonical bounded JSON"):
        _stored_json_value(b"[", "value")
    assert _stored_json_value(b"true", "value") is True
    with pytest.raises(RetrievalStorageError, match="not canonical JSON"):
        _bounded_exact_content(float("nan"), "claim:bad")
    with pytest.raises(RetrievalResourceLimitError, match="UTF-8 bytes"):
        _bounded_exact_content("x" * (1024 * 1024 + 1), "claim:large")

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        with pytest.raises(RetrievalStorageError, match="lexical search failed"):
            _lexical_matches(connection, '"term"', RetrievalFilters(), 1)
    finally:
        connection.close()
