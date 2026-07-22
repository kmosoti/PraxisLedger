import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

import praxisledger.reason_projection as projection
from praxisledger.reason_projection import (
    ReasonProjectionError,
    ReasonProjectionOutputError,
    ReasonProjectionOutputExistsError,
    ReasonProjectionValidationError,
    publish_reason_projection,
    reason_projection_failure_document,
    render_reason_markdown,
    render_reason_okf,
)
from praxisledger.reasoning import (
    ReasoningRevisionMismatchError,
    ReasoningValidationError,
    build_reason_result,
    parse_reason_request,
    parse_reason_result,
)
from praxisledger.retrieval import EvidenceSnapshot, RetrievalResult

REPO_ROOT = Path(__file__).parents[2]
VALID = REPO_ROOT / "fixtures/contracts/valid"


def _load(name: str) -> dict[str, Any]:
    value: object = json.loads((VALID / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return cast(dict[str, Any], value)


def _result():
    return parse_reason_result(_load("reason_result.json"))


def _no_evidence_result():
    request = parse_reason_request(_load("reason_request.json"))
    assert request.retrieval_request is not None
    return build_reason_result(
        request,
        EvidenceSnapshot(request.ledger_revision, (), ()),
        retrieval_result=RetrievalResult(
            request.retrieval_request.request_id, request.ledger_revision, ()
        ),
        traversal_result=None,
        index_fingerprint=None,
        graph_fingerprint=None,
    )


def test_rendered_answer_formats_are_deterministic_inert_and_cited() -> None:
    result = _result()
    markdown = render_reason_markdown(result)
    assert markdown.endswith(b"\n")
    assert b"Abstention reason:" in markdown
    assert b"artifact `sha256:3373229b" in markdown
    assert b"Model execution: `none`" in markdown
    assert markdown == render_reason_markdown(result)

    okf = render_reason_okf(result)
    assert okf.startswith(b'---\ntype: "PraxisLedger Answer"\n')
    assert b"## Abstention" in okf
    assert b"praxisledger://evidence/evt_ingestion_fixture/obs_second_lexically" in okf
    assert b"artifact `sha256:3373229b" in okf
    assert okf == render_reason_okf(result)

    empty = _no_evidence_result()
    empty_markdown = render_reason_markdown(empty)
    assert b"_No structured claims selected._" in empty_markdown
    assert b"_No citations._" in empty_markdown
    assert b"No qualifying evidence was found." in empty_markdown
    assert b"## Abstention" in render_reason_okf(empty)


def test_publish_is_exclusive_private_and_receipted(tmp_path: Path) -> None:
    result = _result()
    target = tmp_path / "answer.md"
    receipt = publish_reason_projection(result, result.ledger_revision, "markdown", target)
    content = target.read_bytes()
    assert receipt.output_path == str(target.resolve())
    assert receipt.content_digest == f"sha256:{hashlib.sha256(content).hexdigest()}"
    assert receipt.byte_size == len(content)
    assert receipt.as_dict()["projection_fingerprint"] == receipt.projection_fingerprint
    assert target.stat().st_mode & 0o777 == 0o600

    with pytest.raises(ReasonProjectionOutputExistsError, match="already exists"):
        publish_reason_projection(result, result.ledger_revision, "markdown", target)
    assert target.read_bytes() == content

    okf = publish_reason_projection(
        result, result.ledger_revision, "okf_v0.1", tmp_path / "answer-okf.md"
    )
    assert okf.projection_kind == "okf_v0.1"


def test_publish_rejects_invalid_kind_revision_and_replay_state(tmp_path: Path) -> None:
    result = _result()
    with pytest.raises(ReasonProjectionValidationError, match="kind"):
        publish_reason_projection(
            result, result.ledger_revision, cast(Any, "html"), tmp_path / "answer.html"
        )
    with pytest.raises(ReasonProjectionValidationError, match="SHA-256"):
        publish_reason_projection(result, "latest", "markdown", tmp_path / "latest.md")
    with pytest.raises(ReasoningRevisionMismatchError, match="does not match execution"):
        publish_reason_projection(result, "sha256:" + "2" * 64, "markdown", tmp_path / "stale.md")
    tampered = replace(result, answer=replace(result.answer, text="tampered"))
    with pytest.raises(ReasonProjectionValidationError, match="does not reproduce"):
        publish_reason_projection(
            tampered, result.ledger_revision, "markdown", tmp_path / "tampered.md"
        )


def test_publish_rejects_unsafe_missing_and_non_directory_parents(tmp_path: Path) -> None:
    result = _result()
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with pytest.raises(ReasonProjectionOutputError, match="symlink"):
        publish_reason_projection(result, result.ledger_revision, "markdown", linked / "answer.md")

    with pytest.raises(ReasonProjectionOutputError, match="parent does not exist"):
        publish_reason_projection(
            result,
            result.ledger_revision,
            "markdown",
            tmp_path / "missing" / "answer.md",
        )

    regular = tmp_path / "regular"
    regular.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ReasonProjectionOutputError, match="not a directory"):
        publish_reason_projection(result, result.ledger_revision, "markdown", regular / "answer.md")


def test_publish_maps_link_races_and_io_failures_without_partial_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _result()

    def raced_link(*args: object, **kwargs: object) -> None:
        raise FileExistsError("raced")

    monkeypatch.setattr(projection.os, "link", raced_link)
    with pytest.raises(ReasonProjectionOutputExistsError, match="already exists"):
        publish_reason_projection(result, result.ledger_revision, "markdown", tmp_path / "race.md")
    assert not tuple(tmp_path.glob(".praxisledger-*"))

    monkeypatch.undo()

    def failed_write(*args: object, **kwargs: object) -> int:
        raise OSError("disk failed")

    monkeypatch.setattr(projection.os, "write", failed_write)
    with pytest.raises(ReasonProjectionOutputError, match="could not publish"):
        publish_reason_projection(
            result, result.ledger_revision, "markdown", tmp_path / "failed.md"
        )
    assert not (tmp_path / "failed.md").exists()
    assert not tuple(tmp_path.glob(".praxisledger-*"))

    monkeypatch.undo()

    def stalled_write(*args: object, **kwargs: object) -> int:
        return 0

    monkeypatch.setattr(projection.os, "write", stalled_write)
    with pytest.raises(ReasonProjectionOutputError, match="made no progress"):
        publish_reason_projection(
            result, result.ledger_revision, "markdown", tmp_path / "stalled.md"
        )
    assert not (tmp_path / "stalled.md").exists()
    assert not tuple(tmp_path.glob(".praxisledger-*"))


def test_projection_size_limit_and_text_helpers_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _result()
    monkeypatch.setattr(projection, "MAX_REASON_PROJECTION_BYTES", 64)
    with pytest.raises(ReasonProjectionValidationError, match="projection exceeds"):
        render_reason_markdown(result)

    monkeypatch.undo()
    assert list(projection._indented("one\r\ntwo\rthree\nfour")) == [
        "    one",
        "    two",
        "    three",
        "    four",
    ]
    buffer = projection._ProjectionBuffer()
    buffer.extend(("line", "", "  "))
    assert buffer.finish() == b"line\n"
    assert projection._yaml_string('a "value"') == '"a \\"value\\""'
    assert projection._number(0.5) == "0.5"
    assert projection._valid_digest("sha256:" + "a" * 64)
    assert not projection._valid_digest("sha256:" + "A" * 64)
    assert not projection._valid_digest(1)


def test_projection_failure_document_is_typed_and_bounded() -> None:
    assert reason_projection_failure_document(
        "markdown", ReasonProjectionValidationError("invalid")
    ) == {
        "schema_version": "praxisledger.reason_projection_result/v1",
        "ok": False,
        "projection_kind": "markdown",
        "error": {"code": "invalid_request", "message": "invalid"},
    }
    failure = reason_projection_failure_document("okf_v0.1", ReasonProjectionError("x" * 5000))
    assert len(failure["error"]["message"]) == 4096
    assert failure["error"]["message"].endswith("...")


def test_create_exclusive_file_closes_descriptor_when_preparation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "answer.md"
    real_close = os.close
    closed: list[int] = []

    def track_close(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    def failed_chmod(*args: object, **kwargs: object) -> None:
        raise OSError("chmod failed")

    monkeypatch.setattr(projection.os, "close", track_close)
    monkeypatch.setattr(projection.os, "fchmod", failed_chmod)
    with pytest.raises(ReasonProjectionOutputError, match="could not publish"):
        projection._create_exclusive_file(target, b"content")
    assert closed
    assert not target.exists()
    assert not tuple(tmp_path.glob(".praxisledger-*"))


def test_projection_failure_accepts_reasoning_errors() -> None:
    failure = reason_projection_failure_document(
        "markdown", ReasoningValidationError("reason failed")
    )
    assert failure["error"] == {"code": "invalid_request", "message": "reason failed"}
