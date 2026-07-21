import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import praxisledger.sqlite_ledger as sqlite_module
from praxisledger.cli import main
from praxisledger.graph_projection import (
    GraphResourceLimitError,
    GraphRevisionMismatchError,
    GraphStorageError,
    ProjectionPolicyError,
    StaleGraphError,
    build_graph_snapshot,
    parse_projection_policy,
)
from praxisledger.graph_traversal import TraversalValidationError, parse_traversal_request
from praxisledger.ledger import Ledger
from praxisledger.sqlite_ledger import SQLiteLedgerRepository

REPO_ROOT = Path(__file__).parents[2]
GRAPH_FIXTURES = REPO_ROOT / "fixtures/graph"
GRAPH_FINGERPRINT = "sha256:779e59139c8ed8e7cc66d27d0689b1b7feed8e1e6f667f5d2ccec044c245dde4"
LEDGER_REVISION = "sha256:745c9400b7c99154b6406fb2fb82b062b7aad75e49362b5f16ccc6e9e73b84df"


def _load(name: str) -> dict[str, Any]:
    value: object = json.loads((GRAPH_FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _events() -> list[dict[str, Any]]:
    return copy.deepcopy(cast(list[dict[str, Any]], _load("canonical-events-v1.json")["events"]))


def _ingest_graph_fixture(ledger: Ledger) -> None:
    for event in _events():
        ledger.ingest_event(event)


def test_graph_rebuild_is_deterministic_persistent_and_historically_traversable(
    tmp_path: Path,
) -> None:
    application = tmp_path / "ledger"
    policy = parse_projection_policy(_load("projection-policy-v1.json"))

    with Ledger.open(application) as ledger:
        assert ledger.graph_projection_state() is None
        _ingest_graph_fixture(ledger)
        assert ledger.ledger_revision() == LEDGER_REVISION

        first = ledger.rebuild_graph(policy)
        second = ledger.rebuild_graph(policy)
        assert first == second
        assert first.graph_fingerprint == GRAPH_FINGERPRINT
        assert first.as_dict()["entity_count"] == 3
        state = ledger.graph_projection_state()
        assert state is not None
        assert state.graph_fingerprint == GRAPH_FINGERPRINT
        assert ledger.integrity_check() == ("ok",)
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        assert (
            repository._connection.execute("SELECT count(*) FROM graph_snapshots").fetchone()[0]
            == 1
        )
        assert repository._connection.execute("SELECT count(*) FROM graph_edges").fetchone()[0] == 0
        assert repository._connection.execute("SELECT count(*) FROM claims").fetchone()[0] == 0

    with Ledger.open(application) as reopened:
        historical = reopened.traverse_graph(_load("historical-request-v1.json"))
        current = reopened.traverse_graph(_load("current-request-v1.json"))
        assert [item.entity.entity_id for item in historical.entities] == [
            "ent_alpha",
            "ent_beta",
            "ent_gamma",
        ]
        assert [item.entity.entity_id for item in current.entities] == [
            "ent_alpha",
            "ent_beta",
        ]
        assert current.conflicts[0].left_claim_id == "claim_alpha_mode_new"
        assert current.conflicts[0].right_claim_id == "claim_alpha_mode_other"


def test_ledger_revalidates_typed_graph_inputs(tmp_path: Path) -> None:
    policy = parse_projection_policy(_load("projection-policy-v1.json"))
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        with pytest.raises(ProjectionPolicyError, match="between 1 and 5000"):
            ledger.rebuild_graph(replace(policy, limits=replace(policy.limits, max_entities=5_001)))

        receipt = ledger.rebuild_graph(policy)
        request = parse_traversal_request(_load("current-request-v1.json"))
        assert request.graph_fingerprint == receipt.graph_fingerprint
        with pytest.raises(TraversalValidationError, match="between 0 and 4"):
            ledger.traverse_graph(replace(request, max_depth=5))


def test_stale_revision_and_concurrent_rebuild_fail_closed(tmp_path: Path) -> None:
    policy = parse_projection_policy(_load("projection-policy-v1.json"))
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        receipt = ledger.rebuild_graph(policy)
        prepared = build_graph_snapshot(ledger.repository.evidence_snapshot(), policy)
        ledger.ingest_event(
            {
                "schema_version": "praxisledger.evidence_event/v1",
                "event_id": "evt_graph_later_note",
                "event_type": "note.recorded",
                "observed_at": "2026-05-02T00:00:00Z",
                "recorded_at": "2026-05-02T00:00:01Z",
                "source": {"system": "test"},
                "observations": [
                    {
                        "observation_id": "obs_graph_later_note",
                        "kind": "note.recorded",
                        "body": "Canonical evidence changed without changing graph facts.",
                    }
                ],
            }
        )
        with pytest.raises(StaleGraphError, match="current ledger"):
            ledger.traverse_graph(_load("current-request-v1.json"))
        with pytest.raises(GraphRevisionMismatchError, match="ledger changed"):
            ledger.repository.replace_graph_snapshot(prepared)

        rebuilt = ledger.rebuild_graph(policy)
        assert rebuilt.graph_fingerprint != receipt.graph_fingerprint
        request = _load("current-request-v1.json")
        request["graph_fingerprint"] = rebuilt.graph_fingerprint
        assert ledger.traverse_graph(request).ledger_revision == rebuilt.ledger_revision


def test_failed_transactional_replacement_preserves_last_valid_snapshot(
    tmp_path: Path,
) -> None:
    policy = parse_projection_policy(_load("projection-policy-v1.json"))
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        original = ledger.rebuild_graph(policy)
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        alternative_document = _load("projection-policy-v1.json")
        alternative_document["policy_id"] = "policy_temporal_graph_alternative"
        alternative = parse_projection_policy(alternative_document)
        candidate = build_graph_snapshot(repository.evidence_snapshot(), alternative)
        repository._connection.execute(
            """
            CREATE TRIGGER reject_projected_entity
            BEFORE INSERT ON projected_entities
            BEGIN
                SELECT RAISE(ABORT, 'injected graph replacement failure');
            END
            """
        )
        with pytest.raises(GraphStorageError, match="atomically rebuild"):
            repository.replace_graph_snapshot(candidate)
        repository._connection.execute("DROP TRIGGER reject_projected_entity")

        state = ledger.graph_projection_state()
        assert state is not None
        assert state.graph_fingerprint == original.graph_fingerprint
        assert ledger.traverse_graph(_load("current-request-v1.json")).graph_fingerprint == (
            original.graph_fingerprint
        )
        assert (
            repository._connection.execute("SELECT count(*) FROM graph_snapshots").fetchone()[0]
            == 1
        )


def test_corrupt_projected_rows_are_detected_before_traversal(tmp_path: Path) -> None:
    policy = parse_projection_policy(_load("projection-policy-v1.json"))
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        receipt = ledger.rebuild_graph(policy)
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        row = repository._connection.execute(
            "SELECT record_json FROM projected_edges WHERE edge_id = ?",
            ("edge_alpha_uses_beta_new",),
        ).fetchone()
        document = json.loads(row[0])
        document["document"]["target_entity_id"] = "ent_gamma"
        repository._connection.execute(
            "UPDATE projected_edges SET record_json = ? WHERE edge_id = ?",
            (
                json.dumps(document, separators=(",", ":"), sort_keys=True),
                "edge_alpha_uses_beta_new",
            ),
        )
        request = _load("current-request-v1.json")
        request["graph_fingerprint"] = receipt.graph_fingerprint
        with pytest.raises(GraphStorageError, match=r"fingerprint|columns"):
            ledger.traverse_graph(request)


def test_graph_cli_is_json_first_for_rebuild_traversal_and_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    application = tmp_path / "ledger"
    for ordinal, event in enumerate(_events()):
        path = tmp_path / f"event-{ordinal}.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        assert (
            main(
                [
                    "ingest",
                    "event",
                    "--application-directory",
                    str(application),
                    "--document",
                    str(path),
                ]
            )
            == 0
        )
        capsys.readouterr()

    rebuild_arguments = [
        "graph",
        "rebuild",
        "--application-directory",
        str(application),
        "--policy",
        str(GRAPH_FIXTURES / "projection-policy-v1.json"),
    ]
    assert main(rebuild_arguments) == 0
    rebuild = json.loads(capsys.readouterr().out)
    assert rebuild["schema_version"] == "praxisledger.graph_projection_result/v1"
    assert rebuild["graph_fingerprint"] == GRAPH_FINGERPRINT

    traverse_arguments = [
        "graph",
        "traverse",
        "--application-directory",
        str(application),
        "--request",
        str(GRAPH_FIXTURES / "current-request-v1.json"),
    ]
    assert main(traverse_arguments) == 0
    traversal = json.loads(capsys.readouterr().out)
    assert traversal["schema_version"] == "praxisledger.traversal_result/v1"
    assert traversal["conflicts"][0]["left_claim_id"] == "claim_alpha_mode_new"

    invalid_policy = tmp_path / "invalid-policy.json"
    invalid_policy.write_text("{}", encoding="utf-8")
    rebuild_arguments[-1] = str(invalid_policy)
    assert main(rebuild_arguments) == 3
    failure = json.loads(capsys.readouterr().err)
    assert failure["error"]["code"] == "invalid_policy"

    missing_request = tmp_path / "missing-request.json"
    traverse_arguments[-1] = str(missing_request)
    assert main(traverse_arguments) == 3
    failure = json.loads(capsys.readouterr().err)
    assert failure["error"]["code"] == "invalid_request"


def test_graph_cli_text_mode_reports_compact_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    application = tmp_path / "ledger"
    with Ledger.open(application) as ledger:
        _ingest_graph_fixture(ledger)

    assert (
        main(
            [
                "graph",
                "rebuild",
                "--application-directory",
                str(application),
                "--policy",
                str(GRAPH_FIXTURES / "projection-policy-v1.json"),
                "--format",
                "text",
            ]
        )
        == 0
    )
    assert "3 entities 3 edges 3 claims 1 conflicts" in capsys.readouterr().out

    assert (
        main(
            [
                "graph",
                "traverse",
                "--application-directory",
                str(application),
                "--request",
                str(GRAPH_FIXTURES / "current-request-v1.json"),
                "--format",
                "text",
            ]
        )
        == 0
    )
    assert "2 entities 2 edges 3 claims" in capsys.readouterr().out


def test_graph_snapshot_requires_a_current_exact_state(tmp_path: Path) -> None:
    missing = "sha256:" + "0" * 64
    with Ledger.open(tmp_path / "ledger") as ledger:
        with pytest.raises(StaleGraphError, match="has not been built"):
            ledger.repository.graph_snapshot(missing)
        _ingest_graph_fixture(ledger)
        receipt = ledger.rebuild_graph(parse_projection_policy(_load("projection-policy-v1.json")))
        with pytest.raises(StaleGraphError, match="is not current"):
            ledger.repository.graph_snapshot(missing)
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        with pytest.raises(StaleGraphError, match="does not exist"):
            sqlite_module._stored_graph_snapshot(repository._connection, missing)
        assert repository.graph_snapshot(receipt.graph_fingerprint).graph_fingerprint == (
            receipt.graph_fingerprint
        )


@pytest.mark.parametrize(
    ("statement", "parameters", "message"),
    [
        (
            "UPDATE graph_snapshots SET policy_id = ?",
            ("policy_wrong",),
            "policy ID",
        ),
        (
            "UPDATE graph_snapshots SET policy_fingerprint = ?",
            ("sha256:" + "9" * 64,),
            "policy fingerprint",
        ),
        (
            "UPDATE graph_snapshots SET entity_count = 2",
            (),
            "counts do not match",
        ),
        (
            "UPDATE projected_entities SET entity_id = ? WHERE entity_id = ?",
            ("ent_wrong", "ent_alpha"),
            "entity identity",
        ),
        (
            "UPDATE projected_edges SET source_entity_id = ? WHERE edge_id = ?",
            ("ent_gamma", "edge_alpha_uses_beta_new"),
            "edge columns",
        ),
        (
            "UPDATE projected_claims SET predicate = ? WHERE claim_id = ?",
            ("capability.changed", "claim_alpha_mode_new"),
            "claim columns",
        ),
        (
            "UPDATE projected_claim_conflicts SET ordinal = 1",
            (),
            "conflict columns",
        ),
    ],
)
def test_graph_snapshot_authenticates_metadata_and_index_columns(
    tmp_path: Path,
    statement: str,
    parameters: tuple[object, ...],
    message: str,
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        receipt = ledger.rebuild_graph(parse_projection_policy(_load("projection-policy-v1.json")))
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        repository._connection.execute(statement, parameters)
        with pytest.raises(GraphStorageError, match=message):
            repository.graph_snapshot(receipt.graph_fingerprint)


def test_graph_storage_helpers_and_size_preflights_reject_untrusted_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(GraphStorageError, match="bounded byte text"):
        sqlite_module._graph_text("text", "value")
    with pytest.raises(GraphStorageError, match="valid UTF-8"):
        sqlite_module._graph_text(b"\xff", "value")
    with pytest.raises(GraphStorageError, match="bounded JSON bytes"):
        sqlite_module._graph_json_object("{}", "value")
    with pytest.raises(GraphStorageError, match="bounded canonical JSON"):
        sqlite_module._graph_json_object(b"{", "value")

    class Cursor:
        def __init__(self, value: object) -> None:
            self.value = value

        def fetchone(self) -> object:
            return self.value

    class Connection:
        def __init__(self, value: object) -> None:
            self.value = value

        def execute(self, *_args: object) -> Cursor:
            return Cursor(self.value)

    with pytest.raises(GraphStorageError, match="invalid size summary"):
        sqlite_module._graph_table_summary(
            cast(Any, Connection(("bad", 0, 0))), "projected_entities", "fingerprint", 1
        )
    with pytest.raises(GraphResourceLimitError, match="more than 1 records"):
        sqlite_module._graph_table_summary(
            cast(Any, Connection((2, 1, 1))), "projected_entities", "fingerprint", 1
        )
    with pytest.raises(GraphStorageError, match="invalid size summary"):
        sqlite_module._graph_table_summary(
            cast(Any, Connection((1, 2, 1))), "projected_entities", "fingerprint", 1
        )
    with pytest.raises(GraphStorageError, match="invalid size summary"):
        sqlite_module._graph_bounded_summary(
            cast(Any, ("bad", 0)), "value", max_records=1, max_bytes=1
        )
    with pytest.raises(GraphResourceLimitError, match="aggregate bytes"):
        sqlite_module._graph_bounded_summary(cast(Any, (1, 2)), "value", max_records=1, max_bytes=1)

    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        receipt = ledger.rebuild_graph(parse_projection_policy(_load("projection-policy-v1.json")))
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        with pytest.raises(GraphResourceLimitError, match="more than 0 records"):
            sqlite_module._graph_table_summary(
                repository._connection,
                "projected_entities",
                receipt.graph_fingerprint,
                0,
            )
        monkeypatch.setattr(sqlite_module, "MAX_GRAPH_SNAPSHOT_BYTES", 1)
        with pytest.raises(GraphResourceLimitError, match="exceeds 1 bytes"):
            repository.graph_snapshot(receipt.graph_fingerprint)


def test_graph_reads_preflight_metadata_and_duplicated_index_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        policy = parse_projection_policy(_load("projection-policy-v1.json"))
        receipt = ledger.rebuild_graph(policy)
        repository = cast(SQLiteLedgerRepository, ledger.repository)

        repository._connection.execute(
            "UPDATE graph_snapshots SET policy_id = ?",
            ("p" * 1_025,),
        )
        with pytest.raises(GraphResourceLimitError, match="metadata exceeds 1024 index bytes"):
            sqlite_module._stored_graph_snapshot(repository._connection, receipt.graph_fingerprint)
        repository._connection.execute(
            "UPDATE graph_snapshots SET policy_id = ?",
            (policy.policy_id,),
        )

        summaries = tuple(
            sqlite_module._graph_table_summary(
                repository._connection,
                table,
                receipt.graph_fingerprint,
                maximum,
            )
            for table, maximum in (
                ("projected_entities", 5_000),
                ("projected_edges", 5_000),
                ("projected_claims", 5_000),
                ("projected_claim_conflicts", 5_000),
            )
        )
        policy_size = repository._connection.execute(
            "SELECT length(CAST(policy_json AS BLOB)) FROM graph_snapshots"
        ).fetchone()[0]
        document_bytes = policy_size + sum(summary[1] for summary in summaries)
        duplicated_bytes = sum(summary[2] - summary[1] for summary in summaries)
        byte_limit = max(document_bytes, duplicated_bytes)
        repository._connection.execute(
            "UPDATE projected_edges SET source_entity_id = ? WHERE edge_id = ?",
            (
                "x" * (byte_limit - duplicated_bytes + len("ent_alpha") + 1),
                "edge_alpha_uses_beta_new",
            ),
        )
        monkeypatch.setattr(sqlite_module, "MAX_GRAPH_SNAPSHOT_BYTES", byte_limit)
        with pytest.raises(GraphResourceLimitError, match="index columns exceed"):
            repository.graph_snapshot(receipt.graph_fingerprint)


def test_repository_rejects_unordered_oversized_and_wrong_snapshot_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = parse_projection_policy(_load("projection-policy-v1.json"))
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        snapshot = build_graph_snapshot(ledger.repository.evidence_snapshot(), policy)
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        with pytest.raises(TypeError, match="GraphSnapshot"):
            repository.replace_graph_snapshot(cast(Any, {}))
        with pytest.raises(GraphStorageError, match=r"entities.*stable"):
            repository.replace_graph_snapshot(
                replace(snapshot, entities=tuple(reversed(snapshot.entities)))
            )
        with pytest.raises(GraphStorageError, match=r"edges.*stable"):
            repository.replace_graph_snapshot(
                replace(snapshot, edges=tuple(reversed(snapshot.edges)))
            )
        with pytest.raises(GraphStorageError, match=r"claims.*stable"):
            repository.replace_graph_snapshot(
                replace(snapshot, claims=tuple(reversed(snapshot.claims)))
            )
        later_conflict = replace(snapshot.conflicts[0], effective_at="2026-05-01T00:00:00Z")
        with pytest.raises(GraphStorageError, match=r"conflicts.*stable"):
            repository.replace_graph_snapshot(
                replace(snapshot, conflicts=(later_conflict, snapshot.conflicts[0]))
            )
        monkeypatch.setattr(sqlite_module, "MAX_GRAPH_SNAPSHOT_BYTES", 1)
        with pytest.raises(GraphResourceLimitError, match="stored bytes"):
            repository.replace_graph_snapshot(snapshot)


def test_repository_readback_mismatch_rolls_back_before_pointer_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = parse_projection_policy(_load("projection-policy-v1.json"))
    with Ledger.open(tmp_path / "ledger") as ledger:
        _ingest_graph_fixture(ledger)
        repository = cast(SQLiteLedgerRepository, ledger.repository)
        original = ledger.rebuild_graph(policy)
        alternative_document = _load("projection-policy-v1.json")
        alternative_document["policy_id"] = "policy_readback_mismatch"
        alternative = build_graph_snapshot(
            repository.evidence_snapshot(), parse_projection_policy(alternative_document)
        )
        real_reader = sqlite_module._stored_graph_snapshot

        def mismatched_reader(connection: object, graph_fingerprint: str) -> object:
            persisted = real_reader(cast(Any, connection), graph_fingerprint)
            return replace(persisted, ledger_revision="sha256:" + "8" * 64)

        monkeypatch.setattr(sqlite_module, "_stored_graph_snapshot", mismatched_reader)
        with pytest.raises(GraphStorageError, match="differs from prepared"):
            repository.replace_graph_snapshot(alternative)
        monkeypatch.setattr(sqlite_module, "_stored_graph_snapshot", real_reader)
        state = ledger.graph_projection_state()
        assert state is not None
        assert state.graph_fingerprint == original.graph_fingerprint
