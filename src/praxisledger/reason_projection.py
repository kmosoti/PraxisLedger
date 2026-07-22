"""Deterministic answer Markdown and OKF v0.1 concept projections."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from praxisledger.reasoning import (
    ReasoningError,
    ReasoningReplayMismatchError,
    ReasoningRevisionMismatchError,
    ReasonResult,
    replay_reason_result,
)
from praxisledger.retrieval import canonical_json

MAX_REASON_PROJECTION_BYTES: Final = 4 * 1024 * 1024
type ReasonProjectionKind = Literal["markdown", "okf_v0.1"]


class ReasonProjectionError(RuntimeError):
    """Stable base class for answer-projection failures."""

    code = "storage_failure"
    exit_code = 5


class ReasonProjectionValidationError(ReasonProjectionError, ValueError):
    """Raised when a projection request violates its public boundary."""

    code = "invalid_request"
    exit_code = 3


class ReasonProjectionOutputExistsError(ReasonProjectionError, FileExistsError):
    """Raised rather than replacing an existing projection target."""

    code = "output_exists"
    exit_code = 4


class ReasonProjectionOutputError(ReasonProjectionError, OSError):
    """Raised when an answer projection cannot be published safely."""


@dataclass(frozen=True, slots=True)
class ReasonProjectionReceipt:
    """Receipt for exact answer-projection bytes published to one new path."""

    projection_kind: ReasonProjectionKind
    ledger_revision: str
    execution_id: str
    answer_id: str
    reason_result_fingerprint: str
    output_path: str
    content_digest: str
    byte_size: int

    @property
    def projection_fingerprint(self) -> str:
        document = {
            "schema_version": "praxisledger.reason-projection/v1",
            "projection_kind": self.projection_kind,
            "ledger_revision": self.ledger_revision,
            "execution_id": self.execution_id,
            "answer_id": self.answer_id,
            "reason_result_fingerprint": self.reason_result_fingerprint,
            "content_digest": self.content_digest,
            "byte_size": self.byte_size,
        }
        encoded = canonical_json(document).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "praxisledger.reason_projection_result/v1",
            "ok": True,
            "projection_kind": self.projection_kind,
            "ledger_revision": self.ledger_revision,
            "execution_id": self.execution_id,
            "answer_id": self.answer_id,
            "reason_result_fingerprint": self.reason_result_fingerprint,
            "output_path": self.output_path,
            "content_digest": self.content_digest,
            "byte_size": self.byte_size,
            "projection_fingerprint": self.projection_fingerprint,
        }


def render_reason_markdown(result: ReasonResult) -> bytes:
    """Render one authenticated answer capsule as inert reviewable Markdown."""

    replayed = replay_reason_result(result)
    output = _ProjectionBuffer()
    answer = replayed.answer
    output.extend(
        (
            "# PraxisLedger Reasoning Projection",
            "",
            f"- Ledger revision: `{replayed.ledger_revision}`",
            f"- Execution: `{replayed.execution_id}`",
            f"- Result fingerprint: `{replayed.result_fingerprint}`",
            f"- Query: `{replayed.request.query.query_id}`",
            f"- Query class: `{replayed.request.query.query_class}`",
            f"- Plan: `{replayed.plan.plan_id}` / `{replayed.plan.plan_fingerprint}`",
            f"- Policy: `{replayed.policy.policy_id}` / `{replayed.policy.policy_fingerprint}`",
            "",
            "This file is a deterministic projection. "
            "The local evidence ledger remains authoritative.",
            "",
            "## Outcome",
            "",
            f"- Status: `{answer.status}`",
            f"- Confidence: `{_number(answer.confidence)}` (deterministic policy score)",
            f"- Compiled at: `{answer.compiled_at}`",
            "",
            "Answer text:",
            "",
        )
    )
    output.extend(_indented(answer.text))
    output.append("")
    if answer.abstention_reason is not None:
        output.extend(("Abstention reason:", ""))
        output.extend(_indented(answer.abstention_reason))
        output.append("")
    _render_claims(output, replayed)
    _render_citations(output, replayed)
    _render_context(output, replayed)
    return output.finish()


def render_reason_okf(result: ReasonResult) -> bytes:
    """Render one Open Knowledge Format v0.1-compatible concept document."""

    replayed = replay_reason_result(result)
    answer = replayed.answer
    output = _ProjectionBuffer()
    tags = ", ".join(
        (_yaml_string("praxisledger"), _yaml_string("answer"), _yaml_string(answer.status))
    )
    output.extend(
        (
            "---",
            f"type: {_yaml_string('PraxisLedger Answer')}",
            f"title: {_yaml_string(f'Answer {answer.answer_id}')}",
            f"description: {_yaml_string(f'{answer.status} answer for {answer.query_id}')}",
            f"resource: {_yaml_string(f'urn:praxisledger:answer:{answer.answer_id}')}",
            f"tags: [{tags}]",
            f"timestamp: {_yaml_string(answer.compiled_at)}",
            f"okf_version: {_yaml_string('0.1')}",
            f"praxisledger_ledger_revision: {_yaml_string(replayed.ledger_revision)}",
            f"praxisledger_execution_id: {_yaml_string(replayed.execution_id)}",
            f"praxisledger_result_fingerprint: {_yaml_string(replayed.result_fingerprint)}",
            f"praxisledger_policy_score: {_number(answer.confidence)}",
            "---",
            "",
            "# Answer",
            "",
            f"Status: `{answer.status}`",
            "",
        )
    )
    output.extend(_indented(answer.text))
    output.append("")
    if answer.abstention_reason is not None:
        output.extend(("## Abstention", ""))
        output.extend(_indented(answer.abstention_reason))
        output.append("")
    _render_claims(output, replayed)
    _render_citations(output, replayed, links=True)
    output.extend(
        (
            "## Replay",
            "",
            f"- Plan fingerprint: `{replayed.plan.plan_fingerprint}`",
            f"- Policy fingerprint: `{replayed.policy.policy_fingerprint}`",
            f"- Pre-compression context: `{replayed.pre_compression_context.content_digest}`",
            f"- Post-compression context: `{replayed.post_compression_context.content_digest}`",
            "",
        )
    )
    return output.finish()


def publish_reason_projection(
    result: ReasonResult,
    requested_revision: str,
    kind: ReasonProjectionKind,
    output_path: str | Path,
) -> ReasonProjectionReceipt:
    """Replay-check and exclusively publish one deterministic projection file."""

    if kind not in {"markdown", "okf_v0.1"}:
        raise ReasonProjectionValidationError("projection kind must be markdown or okf_v0.1")
    if not _valid_digest(requested_revision):
        raise ReasonProjectionValidationError("ledger revision must be a lowercase SHA-256 digest")
    try:
        replayed = replay_reason_result(result)
    except ReasoningReplayMismatchError as error:
        raise ReasonProjectionValidationError(str(error)) from error
    if requested_revision != replayed.ledger_revision:
        raise ReasoningRevisionMismatchError(
            f"requested ledger revision {requested_revision} does not match execution "
            f"{replayed.ledger_revision}"
        )
    content = (
        render_reason_markdown(replayed) if kind == "markdown" else render_reason_okf(replayed)
    )
    target = _absolute_output_path(Path(output_path))
    _create_exclusive_file(target, content)
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    return ReasonProjectionReceipt(
        projection_kind=kind,
        ledger_revision=replayed.ledger_revision,
        execution_id=replayed.execution_id,
        answer_id=replayed.answer.answer_id,
        reason_result_fingerprint=replayed.result_fingerprint,
        output_path=str(target),
        content_digest=digest,
        byte_size=len(content),
    )


def reason_projection_failure_document(
    kind: ReasonProjectionKind, error: ReasonProjectionError | ReasoningError
) -> dict[str, Any]:
    """Return the public failure branch with a bounded message."""

    message = str(error) or error.__class__.__name__
    if len(message) > 4_096:
        message = f"{message[:4_093]}..."
    return {
        "schema_version": "praxisledger.reason_projection_result/v1",
        "ok": False,
        "projection_kind": kind,
        "error": {"code": error.code, "message": message},
    }


def _render_claims(output: _ProjectionBuffer, result: ReasonResult) -> None:
    output.extend(("## Structured claims", ""))
    if not result.source_claims:
        output.extend(("_No structured claims selected._", ""))
        return
    for claim in result.source_claims:
        output.extend((f"### `{claim['claim_id']}`", ""))
        serialized = json.dumps(
            claim, allow_nan=False, ensure_ascii=False, indent=2, sort_keys=True
        )
        output.extend(_indented(serialized))
        output.append("")


def _render_citations(
    output: _ProjectionBuffer, result: ReasonResult, *, links: bool = False
) -> None:
    output.extend(("## Citations", ""))
    if not result.answer.citations:
        output.extend(("_No citations._", ""))
        return
    for event_id, observation_id, artifact_digest in result.answer.citations:
        reference = f"observation:{event_id}:{observation_id}"
        if links:
            line = f"- [{reference}](praxisledger://evidence/{event_id}/{observation_id})"
        else:
            line = f"- `{reference}`"
        if artifact_digest is not None:
            line = f"{line} — artifact `{artifact_digest}`"
        output.append(line)
    output.append("")


def _render_context(output: _ProjectionBuffer, result: ReasonResult) -> None:
    output.extend(
        (
            "## Replay context",
            "",
            f"- Selected evidence: {len(result.selected_evidence)}",
            f"- Pre-compression: `{result.pre_compression_context.content_digest}`",
            f"- Post-compression: `{result.post_compression_context.content_digest}`",
            "- Compression: `identity`",
            "- Model execution: `none`",
            "",
        )
    )


class _ProjectionBuffer:
    def __init__(self) -> None:
        self._content = bytearray()

    def append(self, line: str) -> None:
        encoded = line.encode("utf-8")
        if len(self._content) + len(encoded) + 1 > MAX_REASON_PROJECTION_BYTES:
            raise ReasonProjectionValidationError(
                f"reason projection exceeds {MAX_REASON_PROJECTION_BYTES} UTF-8 bytes"
            )
        self._content.extend(encoded)
        self._content.append(0x0A)

    def extend(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.append(line)

    def finish(self) -> bytes:
        while self._content and self._content[-1] in b" \t\n\r\v\f":
            self._content.pop()
        self._content.append(0x0A)
        return bytes(self._content)


def _indented(value: str) -> Iterator[str]:
    start = 0
    index = 0
    while index < len(value):
        if value[index] not in "\r\n":
            index += 1
            continue
        yield f"    {value[start:index]}"
        if value[index] == "\r" and index + 1 < len(value) and value[index + 1] == "\n":
            index += 2
        else:
            index += 1
        start = index
    yield f"    {value[start:]}"


def _yaml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _number(value: float) -> str:
    return canonical_json(value)


def _valid_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 71
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _absolute_output_path(path: Path) -> Path:
    target = Path(os.path.abspath(os.fspath(path.expanduser())))
    current = Path(target.anchor)
    for part in target.parts[1:-1]:
        current /= part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError as error:
            raise ReasonProjectionOutputError(
                f"projection parent does not exist: {current}"
            ) from error
        if stat.S_ISLNK(mode):
            raise ReasonProjectionOutputError(
                f"projection path must not traverse a symlink: {current}"
            )
    if not target.parent.is_dir():
        raise ReasonProjectionOutputError(f"projection parent is not a directory: {target.parent}")
    if target.exists() or target.is_symlink():
        raise ReasonProjectionOutputExistsError(f"projection output already exists: {target}")
    return target


def _create_exclusive_file(target: Path, content: bytes) -> None:
    descriptor: int | None = None
    temporary_path: str | None = None
    try:
        descriptor, temporary_path = tempfile.mkstemp(prefix=".praxisledger-", dir=target.parent)
        os.fchmod(descriptor, 0o600)
        view = memoryview(content)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise ReasonProjectionOutputError("projection write made no progress")
            view = view[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        try:
            os.link(temporary_path, target, follow_symlinks=False)
        except FileExistsError as error:
            raise ReasonProjectionOutputExistsError(
                f"projection output already exists: {target}"
            ) from error
    except ReasonProjectionError:
        raise
    except OSError as error:
        raise ReasonProjectionOutputError(
            f"could not publish reasoning projection: {target}"
        ) from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_path is not None:
            with suppress(FileNotFoundError):
                os.unlink(temporary_path)
