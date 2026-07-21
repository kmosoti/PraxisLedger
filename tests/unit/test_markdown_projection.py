import hashlib
import json
from pathlib import Path
from typing import Any, cast

import pytest

from praxisledger.ingestion import validate_artifact_document, validate_event_document
from praxisledger.markdown_projection import (
    ProjectionError,
    ProjectionOutputError,
    ProjectionOutputExistsError,
    ProjectionValidationError,
    projection_failure_document,
    publish_markdown_projection,
    render_evidence_markdown,
)
from praxisledger.retrieval import (
    EvidenceSnapshot,
    RetrievalResourceLimitError,
    RetrievalRevisionMismatchError,
)

REPO_ROOT = Path(__file__).parents[2]
INGESTION_FIXTURES = REPO_ROOT / "fixtures/ingestion"


def _load(name: str) -> dict[str, Any]:
    value: object = json.loads((INGESTION_FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _snapshot(*, body: str | None = None) -> EvidenceSnapshot:
    artifact = validate_artifact_document(_load("artifact-v1.json"))
    event_document = _load("evidence-event-v1.json")
    if body is not None:
        event_document["observations"][0]["body"] = body
    event = validate_event_document(event_document)
    return EvidenceSnapshot(
        ledger_revision="sha256:" + "1" * 64,
        artifacts=(artifact,),
        events=(event,),
    )


def test_renderer_is_deterministic_revision_named_and_quotes_untrusted_markdown() -> None:
    snapshot = _snapshot(body="# forged heading\n<script>alert(1)</script>\r\nfinal")

    first = render_evidence_markdown(snapshot)
    second = render_evidence_markdown(snapshot)
    text = first.decode("utf-8")

    assert first == second
    assert text.startswith("# PraxisLedger Evidence Projection\n\nLedger revision: `sha256:")
    assert "\n    # forged heading\n    <script>alert(1)</script>\n    final\n" in text
    assert "observation:evt_ingestion_fixture:obs_second_lexically" in text
    assert "\r" not in text
    assert text.endswith("\n")


def test_projection_creates_exact_digest_and_never_overwrites(tmp_path: Path) -> None:
    snapshot = _snapshot()
    output = tmp_path / "evidence.md"

    receipt = publish_markdown_projection(snapshot, snapshot.ledger_revision, output)
    content = output.read_bytes()

    assert receipt.output_path == str(output.resolve())
    assert receipt.byte_size == len(content)
    assert receipt.content_digest == f"sha256:{hashlib.sha256(content).hexdigest()}"
    assert receipt.as_dict()["projection_fingerprint"].startswith("sha256:")
    assert output.stat().st_mode & 0o777 == 0o600

    with pytest.raises(ProjectionOutputExistsError, match="already exists"):
        publish_markdown_projection(snapshot, snapshot.ledger_revision, output)
    assert output.read_bytes() == content


def test_projection_fails_closed_on_invalid_or_stale_revision(tmp_path: Path) -> None:
    snapshot = _snapshot()
    with pytest.raises(ProjectionValidationError, match="SHA-256"):
        publish_markdown_projection(snapshot, "latest", tmp_path / "invalid.md")
    with pytest.raises(RetrievalRevisionMismatchError, match="not current"):
        publish_markdown_projection(snapshot, "sha256:" + "2" * 64, tmp_path / "stale.md")
    assert not (tmp_path / "invalid.md").exists()
    assert not (tmp_path / "stale.md").exists()


def test_projection_rejects_symlinked_parent(tmp_path: Path) -> None:
    real_parent = tmp_path / "real"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked"
    linked_parent.symlink_to(real_parent, target_is_directory=True)

    with pytest.raises(ProjectionOutputError, match="symlink"):
        publish_markdown_projection(
            _snapshot(), "sha256:" + "1" * 64, linked_parent / "evidence.md"
        )
    assert not (real_parent / "evidence.md").exists()


def test_empty_projection_and_failure_envelope_are_deterministic() -> None:
    snapshot = EvidenceSnapshot(
        ledger_revision="sha256:" + "3" * 64,
        artifacts=(),
        events=(),
    )
    text = render_evidence_markdown(snapshot).decode("utf-8")
    assert "_No artifacts._" in text
    assert "_No evidence events._" in text
    assert projection_failure_document(ProjectionError("failed")) == {
        "schema_version": "praxisledger.projection_result/v1",
        "ok": False,
        "projection_kind": "markdown",
        "error": {"code": "storage_failure", "message": "failed"},
    }


def test_projection_byte_limit_stops_rendering_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = _snapshot(body="line\n" * 100)
    monkeypatch.setattr("praxisledger.markdown_projection.MAX_MARKDOWN_PROJECTION_BYTES", 256)
    output = tmp_path / "oversized.md"

    with pytest.raises(RetrievalResourceLimitError, match="Markdown projection exceeds"):
        publish_markdown_projection(snapshot, snapshot.ledger_revision, output)
    assert not output.exists()


def test_projection_rejects_missing_and_non_directory_parents(tmp_path: Path) -> None:
    snapshot = _snapshot()
    with pytest.raises(ProjectionOutputError, match="parent does not exist"):
        publish_markdown_projection(
            snapshot, snapshot.ledger_revision, tmp_path / "missing" / "evidence.md"
        )

    regular_file = tmp_path / "regular-file"
    regular_file.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ProjectionOutputError, match="not a directory"):
        publish_markdown_projection(
            snapshot, snapshot.ledger_revision, regular_file / "evidence.md"
        )


def test_projection_maps_publish_races_and_io_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = _snapshot()

    def race_link(*args: object, **kwargs: object) -> None:
        raise FileExistsError("raced")

    monkeypatch.setattr("praxisledger.markdown_projection.os.link", race_link)
    with pytest.raises(ProjectionOutputExistsError, match="already exists"):
        publish_markdown_projection(snapshot, snapshot.ledger_revision, tmp_path / "race.md")
    assert not (tmp_path / "race.md").exists()
    assert not tuple(tmp_path.glob(".praxisledger-*"))

    def failed_write(*args: object, **kwargs: object) -> int:
        raise OSError("disk failure")

    monkeypatch.undo()
    monkeypatch.setattr("praxisledger.markdown_projection.os.write", failed_write)
    with pytest.raises(ProjectionOutputError, match="could not publish"):
        publish_markdown_projection(snapshot, snapshot.ledger_revision, tmp_path / "failed.md")
    assert not (tmp_path / "failed.md").exists()
    assert not tuple(tmp_path.glob(".praxisledger-*"))
