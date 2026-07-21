"""Deterministic, revision-bound Markdown projection of canonical evidence."""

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
from typing import Any

from praxisledger.retrieval import (
    EvidenceSnapshot,
    RetrievalError,
    RetrievalResourceLimitError,
    RetrievalRevisionMismatchError,
    bounded_error_message,
)

MAX_MARKDOWN_PROJECTION_BYTES = 32 * 1024 * 1024


class ProjectionError(RuntimeError):
    """Stable base class for Markdown projection failures."""

    code = "storage_failure"
    exit_code = 5


class ProjectionOutputExistsError(ProjectionError, FileExistsError):
    """Raised rather than overwriting an existing projection target."""

    code = "output_exists"
    exit_code = 4


class ProjectionValidationError(ProjectionError, ValueError):
    """Raised when projection arguments violate the public boundary."""

    code = "invalid_request"
    exit_code = 3


class ProjectionOutputError(ProjectionError, OSError):
    """Raised when a projection cannot be published safely."""


@dataclass(frozen=True, slots=True)
class ProjectionReceipt:
    """Versioned receipt for exact Markdown bytes published to one path."""

    ledger_revision: str
    output_path: str
    content_digest: str
    byte_size: int

    @property
    def projection_fingerprint(self) -> str:
        document = {
            "schema_version": "praxisledger.markdown-projection/v1",
            "ledger_revision": self.ledger_revision,
            "content_digest": self.content_digest,
            "byte_size": self.byte_size,
        }
        encoded = json.dumps(document, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return f"sha256:{hashlib.sha256(encoded).hexdigest()}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "praxisledger.projection_result/v1",
            "ok": True,
            "projection_kind": "markdown",
            "ledger_revision": self.ledger_revision,
            "output_path": self.output_path,
            "content_digest": self.content_digest,
            "byte_size": self.byte_size,
            "projection_fingerprint": self.projection_fingerprint,
        }


def render_evidence_markdown(snapshot: EvidenceSnapshot) -> bytes:
    """Render canonical artifact metadata and events in fixed identity order."""

    output = _MarkdownBuffer(MAX_MARKDOWN_PROJECTION_BYTES)
    output.extend(
        (
            "# PraxisLedger Evidence Projection",
            "",
            f"Ledger revision: `{snapshot.ledger_revision}`",
            "",
            "This document is a deterministic projection. The local ledger remains authoritative.",
            "",
            "## Artifacts",
            "",
        )
    )
    if not snapshot.artifacts:
        output.extend(("_No artifacts._", ""))
    for artifact in snapshot.artifacts:
        output.extend(
            (
                f"### `{artifact.digest}`",
                "",
                f"- Citation: `artifact:{artifact.digest}`",
                f"- Media type: `{artifact.media_type}`",
                f"- Original bytes: {artifact.original_byte_size}",
                f"- Created at: `{artifact.created_at}`",
                "",
            )
        )

    output.extend(("## Evidence events", ""))
    if not snapshot.events:
        output.extend(("_No evidence events._", ""))
    for event in snapshot.events:
        output.extend(
            (
                f"### `{event.event_id}`",
                "",
                f"- Citation: `event:{event.event_id}`",
                f"- Type: `{event.event_type}`",
                f"- Observed at: `{event.observed_at}`",
                f"- Recorded at: `{event.recorded_at}`",
                "",
            )
        )
        if event.artifact_digests:
            output.extend(("Artifacts:", ""))
            output.extend(f"- `artifact:{digest}`" for digest in event.artifact_digests)
            output.append("")
        output.extend(("Observations:", ""))
        for observation in event.observations:
            citation = f"observation:{event.event_id}:{observation.observation_id}"
            output.extend(
                (
                    f"#### `{observation.observation_id}`",
                    "",
                    f"- Citation: `{citation}`",
                    f"- Kind: `{observation.kind}`",
                    "",
                    "Evidence text:",
                    "",
                )
            )
            for line in _normalized_lines(observation.body):
                output.append(f"    {line}" if line else "    ")
            output.append("")
    return output.finish()


def publish_markdown_projection(
    snapshot: EvidenceSnapshot, requested_revision: str, output_path: str | Path
) -> ProjectionReceipt:
    """Verify the revision and atomically create a non-overwriting projection file."""

    if not (
        isinstance(requested_revision, str)
        and len(requested_revision) == 71
        and requested_revision.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in requested_revision[7:])
    ):
        raise ProjectionValidationError("ledger revision must be a lowercase SHA-256 digest")
    if requested_revision != snapshot.ledger_revision:
        raise RetrievalRevisionMismatchError(
            f"requested ledger revision {requested_revision} is not current "
            f"{snapshot.ledger_revision}"
        )
    content = render_evidence_markdown(snapshot)
    target = _absolute_output_path(Path(output_path))
    _create_exclusive_file(target, content)
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    return ProjectionReceipt(
        ledger_revision=snapshot.ledger_revision,
        output_path=str(target),
        content_digest=digest,
        byte_size=len(content),
    )


def projection_failure_document(
    error: ProjectionError | RetrievalError,
) -> dict[str, Any]:
    """Return the failure branch of projection_result/v1."""

    return {
        "schema_version": "praxisledger.projection_result/v1",
        "ok": False,
        "projection_kind": "markdown",
        "error": {"code": error.code, "message": bounded_error_message(error)},
    }


class _MarkdownBuffer:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._content = bytearray()

    def append(self, line: str) -> None:
        encoded = line.encode("utf-8")
        if len(self._content) + len(encoded) + 1 > self._limit:
            raise RetrievalResourceLimitError(
                f"Markdown projection exceeds {self._limit} UTF-8 bytes"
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


def _normalized_lines(value: str) -> Iterator[str]:
    start = 0
    index = 0
    while index < len(value):
        if value[index] not in "\r\n":
            index += 1
            continue
        yield value[start:index]
        if value[index] == "\r" and index + 1 < len(value) and value[index + 1] == "\n":
            index += 2
        else:
            index += 1
        start = index
    yield value[start:]


def _absolute_output_path(path: Path) -> Path:
    target = Path(os.path.abspath(os.fspath(path.expanduser())))
    current = Path(target.anchor)
    for part in target.parts[1:-1]:
        current /= part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError as error:
            raise ProjectionOutputError(f"projection parent does not exist: {current}") from error
        if stat.S_ISLNK(mode):
            raise ProjectionOutputError(f"projection path must not traverse a symlink: {current}")
    if not target.parent.is_dir():
        raise ProjectionOutputError(f"projection parent is not a directory: {target.parent}")
    if target.exists() or target.is_symlink():
        raise ProjectionOutputExistsError(f"projection output already exists: {target}")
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
            view = view[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        try:
            os.link(temporary_path, target, follow_symlinks=False)
        except FileExistsError as error:
            raise ProjectionOutputExistsError(
                f"projection output already exists: {target}"
            ) from error
    except ProjectionError:
        raise
    except OSError as error:
        raise ProjectionOutputError(f"could not publish Markdown projection: {target}") from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_path is not None:
            with suppress(FileNotFoundError):
                os.unlink(temporary_path)
