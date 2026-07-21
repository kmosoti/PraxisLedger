"""Immutable filesystem content-addressed storage for original artifact bytes."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Final, Literal, Protocol, Self

DEFAULT_MAX_ARTIFACT_BYTES: Final = 64 * 1024 * 1024
DEFAULT_MAX_AUDIT_ENTRIES: Final = 100_000
DEFAULT_MAX_AUDIT_BYTES: Final = 1024 * 1024 * 1024
_READ_CHUNK_BYTES: Final = 64 * 1024
_DIGEST_PATTERN: Final = re.compile(r"sha256:[0-9a-f]{64}")
_HEX_PATTERN: Final = re.compile(r"[0-9a-f]{64}")
_DIRECTORY_FLAGS: Final = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_READ_FLAGS: Final = (
    os.O_RDONLY
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_WRITE_FLAGS: Final = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


class ArtifactStoreError(RuntimeError):
    """Base error for filesystem artifact-store failures."""


class ArtifactAuditLimitError(ArtifactStoreError):
    """Raised when a read-only audit exceeds a configured resource bound."""


class InvalidArtifactDigestError(ValueError):
    """Raised when a caller supplies a non-canonical artifact digest."""


class ArtifactTooLargeError(ValueError):
    """Raised before an artifact exceeds the configured memory and storage bound."""


class ArtifactNotFoundError(FileNotFoundError):
    """Raised when a valid digest has no stored artifact."""


class ArtifactCorruptionError(ArtifactStoreError):
    """Raised when stored bytes do not match their digest identity."""


class UnsafeArtifactPathError(ArtifactStoreError):
    """Raised when a store path is a symlink or another unsafe file type."""


@dataclass(frozen=True, slots=True)
class StoredArtifact:
    """Result of publishing bytes into the immutable store."""

    digest: str
    original_byte_size: int
    stored_byte_size: int
    storage_encoding: Literal["identity"]
    created: bool

    @property
    def byte_size(self) -> int:
        """Return the original size for callers that do not need encoding metadata."""

        return self.original_byte_size


@dataclass(frozen=True, order=True, slots=True)
class ArtifactAuditFinding:
    """One deterministic filesystem audit finding."""

    path: str
    reason: str


@dataclass(frozen=True, slots=True)
class ArtifactAudit:
    """Read-only inventory of valid and anomalous artifact-store files."""

    valid: tuple[str, ...]
    corrupt: tuple[ArtifactAuditFinding, ...]
    orphaned: tuple[ArtifactAuditFinding, ...]
    incomplete: tuple[ArtifactAuditFinding, ...]


class ArtifactStore(Protocol):
    """Typed port implemented by immutable artifact-storage adapters."""

    @property
    def root(self) -> Path:
        """Return the adapter's diagnostic storage root."""

    @property
    def max_artifact_bytes(self) -> int:
        """Return the enforced original-byte limit."""

    @property
    def max_audit_entries(self) -> int:
        """Return the maximum filesystem entries inspected by one audit."""

    @property
    def max_audit_bytes(self) -> int:
        """Return the maximum aggregate bytes hashed by one audit."""

    def put(self, data: bytes) -> StoredArtifact:
        """Publish or deduplicate original bytes."""

    def read(self, digest: str) -> bytes:
        """Read and verify original bytes by canonical digest."""

    def audit(self) -> ArtifactAudit:
        """Inventory valid and anomalous files without mutation."""

    def close(self) -> None:
        """Release adapter resources."""


def _validate_max_artifact_bytes(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_artifact_bytes must be an integer")
    if value < 0:
        raise ValueError("max_artifact_bytes must be non-negative")
    return value


def _validate_max_audit_entries(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_audit_entries must be an integer")
    if value <= 0:
        raise ValueError("max_audit_entries must be positive")
    return value


def _validate_max_audit_bytes(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_audit_bytes must be an integer")
    if value < 0:
        raise ValueError("max_audit_bytes must be non-negative")
    return value


def validate_artifact_digest(digest: str) -> str:
    """Return a canonical SHA-256 digest or reject the complete input."""

    if not isinstance(digest, str):
        raise TypeError("artifact digest must be a string")
    if _DIGEST_PATTERN.fullmatch(digest) is None:
        raise InvalidArtifactDigestError(
            "artifact digest must match sha256:<64 lowercase hexadecimal characters>"
        )
    return digest


def digest_bytes(data: bytes) -> str:
    """Compute the canonical identity of original, uncompressed bytes."""

    if not isinstance(data, bytes):
        raise TypeError("artifact data must be bytes")
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _absolute_without_resolving(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _open_directory_at(parent_fd: int, name: str, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        else:
            os.fsync(parent_fd)
    try:
        return os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise UnsafeArtifactPathError(
            f"artifact store component is not a safe directory: {name}"
        ) from error


def _open_root_directory(path: Path) -> int:
    if path == Path(path.anchor):
        raise UnsafeArtifactPathError("artifact store root must not be the filesystem root")

    try:
        root_stat = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(root_stat.st_mode):
            raise UnsafeArtifactPathError(
                f"artifact store path must not traverse a symlink: {path}"
            )
        if not stat.S_ISDIR(root_stat.st_mode):
            raise NotADirectoryError(path)

    current_path = Path(path.anchor)
    try:
        current_fd = os.open(current_path, _DIRECTORY_FLAGS)
    except OSError as error:
        raise UnsafeArtifactPathError(
            f"artifact store root anchor is not a safe directory: {current_path}"
        ) from error

    try:
        for part in path.parts[1:]:
            current_path /= part
            try:
                next_fd = _open_directory_at(current_fd, part, create=True)
            except (OSError, UnsafeArtifactPathError) as error:
                raise UnsafeArtifactPathError(
                    "artifact store path must not traverse a symlink or unsafe component: "
                    f"{current_path}"
                ) from error
            os.close(current_fd)
            current_fd = next_fd
    except BaseException:
        os.close(current_fd)
        raise
    return current_fd


def _validate_private_root(root_fd: int, path: Path) -> None:
    root_stat = os.fstat(root_fd)
    if root_stat.st_uid != os.geteuid():
        raise UnsafeArtifactPathError(
            f"artifact store root must be owned by effective user {os.geteuid()}: {path}"
        )
    mode = stat.S_IMODE(root_stat.st_mode)
    if mode != 0o700:
        raise UnsafeArtifactPathError(
            f"artifact store root must have private mode 0700, found {mode:04o}: {path}"
        )


class FilesystemArtifactStore:
    """Descriptor-anchored, no-overwrite store keyed by original-byte SHA-256."""

    def __init__(
        self,
        root: Path,
        root_fd: int,
        max_artifact_bytes: int,
        max_audit_entries: int,
        max_audit_bytes: int,
    ) -> None:
        self._root = root
        self._root_fd = root_fd
        self._max_artifact_bytes = max_artifact_bytes
        self._max_audit_entries = max_audit_entries
        self._max_audit_bytes = max_audit_bytes
        self._lock = threading.Lock()
        self._closed = False

    @classmethod
    def open(
        cls,
        root: str | Path,
        *,
        max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
        max_audit_entries: int = DEFAULT_MAX_AUDIT_ENTRIES,
        max_audit_bytes: int = DEFAULT_MAX_AUDIT_BYTES,
    ) -> Self:
        """Open or create a private artifact root without following symlinks."""

        limit = _validate_max_artifact_bytes(max_artifact_bytes)
        audit_limit = _validate_max_audit_entries(max_audit_entries)
        audit_byte_limit = _validate_max_audit_bytes(max_audit_bytes)
        root_path = _absolute_without_resolving(Path(root))
        root_fd = _open_root_directory(root_path)
        try:
            _validate_private_root(root_fd, root_path)
        except BaseException:
            os.close(root_fd)
            raise
        return cls(root_path, root_fd, limit, audit_limit, audit_byte_limit)

    @property
    def root(self) -> Path:
        return self._root

    @property
    def max_artifact_bytes(self) -> int:
        return self._max_artifact_bytes

    @property
    def max_audit_entries(self) -> int:
        return self._max_audit_entries

    @property
    def max_audit_bytes(self) -> int:
        return self._max_audit_bytes

    def path_for(self, digest: str) -> Path:
        """Return the deterministic diagnostic path for a validated digest."""

        hexadecimal = validate_artifact_digest(digest)[7:]
        return self._root / "sha256" / hexadecimal[:2] / hexadecimal[2:4] / hexadecimal

    def put(self, data: bytes) -> StoredArtifact:
        """Publish bytes once, or verify and deduplicate an existing artifact."""

        with self._lock:
            return self._put(data)

    def _put(self, data: bytes) -> StoredArtifact:
        self._require_open()
        if not isinstance(data, bytes):
            raise TypeError("artifact data must be bytes")
        if len(data) > self._max_artifact_bytes:
            raise ArtifactTooLargeError(
                f"artifact contains {len(data)} bytes; limit is {self._max_artifact_bytes}"
            )

        digest = digest_bytes(data)
        hexadecimal = digest[7:]
        leaf_fd = self._open_leaf(hexadecimal, create=True)
        temporary_name = f".tmp-{os.getpid()}-{secrets.token_hex(12)}"
        temporary_fd: int | None = None
        try:
            temporary_fd = os.open(temporary_name, _WRITE_FLAGS, 0o600, dir_fd=leaf_fd)
            view = memoryview(data)
            written = 0
            while written < len(view):
                count = os.write(temporary_fd, view[written:])
                if count == 0:
                    raise ArtifactStoreError("artifact temporary write made no progress")
                written += count
            os.fsync(temporary_fd)
            os.close(temporary_fd)
            temporary_fd = None

            try:
                os.link(
                    temporary_name,
                    hexadecimal,
                    src_dir_fd=leaf_fd,
                    dst_dir_fd=leaf_fd,
                    follow_symlinks=False,
                )
                created = True
                os.fsync(leaf_fd)
            except FileExistsError:
                created = False

            self._read_at(leaf_fd, hexadecimal, digest)
            return StoredArtifact(
                digest=digest,
                original_byte_size=len(data),
                stored_byte_size=len(data),
                storage_encoding="identity",
                created=created,
            )
        finally:
            if temporary_fd is not None:
                os.close(temporary_fd)
            try:
                os.unlink(temporary_name, dir_fd=leaf_fd)
            except FileNotFoundError:
                pass
            else:
                os.fsync(leaf_fd)
            os.close(leaf_fd)

    def read(self, digest: str) -> bytes:
        """Return bytes only after validating their path, size, type, and digest."""

        with self._lock:
            return self._read(digest)

    def _read(self, digest: str) -> bytes:
        self._require_open()
        canonical = validate_artifact_digest(digest)
        hexadecimal = canonical[7:]
        try:
            leaf_fd = self._open_leaf(hexadecimal, create=False)
        except FileNotFoundError as error:
            raise ArtifactNotFoundError(canonical) from error
        try:
            return self._read_at(leaf_fd, hexadecimal, canonical)
        finally:
            os.close(leaf_fd)

    def audit(self) -> ArtifactAudit:
        """Inventory anomalies without changing or deleting any stored file."""

        with self._lock:
            return self._audit()

    def _audit(self) -> ArtifactAudit:
        self._require_open()
        valid: list[str] = []
        corrupt: list[ArtifactAuditFinding] = []
        orphaned: list[ArtifactAuditFinding] = []
        incomplete: list[ArtifactAuditFinding] = []
        entries_seen = [0]
        bytes_seen = [0]
        self._audit_directory(
            self._root_fd,
            (),
            valid=valid,
            corrupt=corrupt,
            orphaned=orphaned,
            incomplete=incomplete,
            entries_seen=entries_seen,
            bytes_seen=bytes_seen,
        )
        return ArtifactAudit(
            valid=tuple(sorted(valid)),
            corrupt=tuple(sorted(corrupt)),
            orphaned=tuple(sorted(orphaned)),
            incomplete=tuple(sorted(incomplete)),
        )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            os.close(self._root_fd)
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

    def _open_leaf(self, hexadecimal: str, *, create: bool) -> int:
        algorithm_fd = _open_directory_at(self._root_fd, "sha256", create=create)
        try:
            first_fd = _open_directory_at(algorithm_fd, hexadecimal[:2], create=create)
        finally:
            os.close(algorithm_fd)
        try:
            return _open_directory_at(first_fd, hexadecimal[2:4], create=create)
        finally:
            os.close(first_fd)

    def _read_at(self, parent_fd: int, name: str, expected_digest: str) -> bytes:
        payload, _ = self._consume_at(
            parent_fd,
            name,
            expected_digest,
            collect=True,
            audit_bytes_seen=None,
        )
        if payload is None:
            raise AssertionError("collecting artifact read returned no payload")
        return payload

    def _verify_at(
        self,
        parent_fd: int,
        name: str,
        expected_digest: str,
        audit_bytes_seen: list[int],
    ) -> int:
        _, byte_size = self._consume_at(
            parent_fd,
            name,
            expected_digest,
            collect=False,
            audit_bytes_seen=audit_bytes_seen,
        )
        return byte_size

    def _consume_at(
        self,
        parent_fd: int,
        name: str,
        expected_digest: str,
        *,
        collect: bool,
        audit_bytes_seen: list[int] | None,
    ) -> tuple[bytes | None, int]:
        try:
            descriptor = os.open(name, _READ_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError as error:
            raise ArtifactNotFoundError(expected_digest) from error
        except OSError as error:
            raise UnsafeArtifactPathError(
                f"artifact path is a symlink or unsafe file: {expected_digest}"
            ) from error

        try:
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode):
                raise UnsafeArtifactPathError(
                    f"artifact path is not a regular file: {expected_digest}"
                )
            if file_stat.st_size > self._max_artifact_bytes:
                raise ArtifactTooLargeError(
                    f"stored artifact contains {file_stat.st_size} bytes; "
                    f"limit is {self._max_artifact_bytes}"
                )
            if (
                audit_bytes_seen is not None
                and file_stat.st_size > self._max_audit_bytes - audit_bytes_seen[0]
            ):
                raise ArtifactAuditLimitError(
                    f"artifact audit exceeded byte limit {self._max_audit_bytes}"
                )

            chunks: list[bytes] | None = [] if collect else None
            byte_size = 0
            hasher = hashlib.sha256()
            while True:
                read_size = _READ_CHUNK_BYTES
                if audit_bytes_seen is not None:
                    remaining = self._max_audit_bytes - audit_bytes_seen[0]
                    read_size = min(read_size, remaining + 1)
                chunk = os.read(descriptor, read_size)
                if not chunk:
                    break
                byte_size += len(chunk)
                if byte_size > self._max_artifact_bytes:
                    raise ArtifactTooLargeError(
                        f"stored artifact exceeds limit {self._max_artifact_bytes}"
                    )
                if audit_bytes_seen is not None:
                    if len(chunk) > self._max_audit_bytes - audit_bytes_seen[0]:
                        raise ArtifactAuditLimitError(
                            f"artifact audit exceeded byte limit {self._max_audit_bytes}"
                        )
                    audit_bytes_seen[0] += len(chunk)
                if chunks is not None:
                    chunks.append(chunk)
                hasher.update(chunk)
        finally:
            os.close(descriptor)

        actual_digest = f"sha256:{hasher.hexdigest()}"
        if actual_digest != expected_digest:
            raise ArtifactCorruptionError(
                f"artifact digest mismatch: expected {expected_digest}, got {actual_digest}"
            )
        return (None if chunks is None else b"".join(chunks), byte_size)

    def _audit_directory(
        self,
        directory_fd: int,
        parts: tuple[str, ...],
        *,
        valid: list[str],
        corrupt: list[ArtifactAuditFinding],
        orphaned: list[ArtifactAuditFinding],
        incomplete: list[ArtifactAuditFinding],
        entries_seen: list[int],
        bytes_seen: list[int],
    ) -> None:
        ordered_names: list[str] = []
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                entries_seen[0] += 1
                if entries_seen[0] > self._max_audit_entries:
                    raise ArtifactAuditLimitError(
                        f"artifact audit exceeded entry limit {self._max_audit_entries}"
                    )
                ordered_names.append(entry.name)
        ordered_names.sort()
        for name in ordered_names:
            child_parts = (*parts, name)
            relative_path = "/".join(child_parts)
            expected_digest = self._digest_for_parts(child_parts)

            if name.startswith(".tmp-"):
                incomplete.append(ArtifactAuditFinding(relative_path, "incomplete-write"))
                continue
            try:
                entry_stat = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                orphaned.append(ArtifactAuditFinding(relative_path, "vanished"))
                continue
            if stat.S_ISLNK(entry_stat.st_mode):
                finding = ArtifactAuditFinding(relative_path, "symbolic-link")
                (corrupt if expected_digest is not None else orphaned).append(finding)
                continue
            if stat.S_ISDIR(entry_stat.st_mode):
                if len(child_parts) >= 4:
                    finding = ArtifactAuditFinding(relative_path, "non-regular-file")
                    (corrupt if expected_digest is not None else orphaned).append(finding)
                    continue
                try:
                    child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                except OSError:
                    orphaned.append(ArtifactAuditFinding(relative_path, "unsafe-directory"))
                    continue
                try:
                    self._audit_directory(
                        child_fd,
                        child_parts,
                        valid=valid,
                        corrupt=corrupt,
                        orphaned=orphaned,
                        incomplete=incomplete,
                        entries_seen=entries_seen,
                        bytes_seen=bytes_seen,
                    )
                finally:
                    os.close(child_fd)
                continue
            if not stat.S_ISREG(entry_stat.st_mode):
                finding = ArtifactAuditFinding(relative_path, "non-regular-file")
                (corrupt if expected_digest is not None else orphaned).append(finding)
                continue
            if expected_digest is None:
                orphaned.append(ArtifactAuditFinding(relative_path, "non-canonical-path"))
                continue

            try:
                self._verify_at(
                    directory_fd,
                    name,
                    expected_digest,
                    bytes_seen,
                )
            except ArtifactCorruptionError:
                corrupt.append(ArtifactAuditFinding(relative_path, "digest-mismatch"))
            except ArtifactTooLargeError:
                corrupt.append(ArtifactAuditFinding(relative_path, "oversized"))
            except UnsafeArtifactPathError:
                corrupt.append(ArtifactAuditFinding(relative_path, "unsafe-file"))
            except ArtifactNotFoundError:
                corrupt.append(ArtifactAuditFinding(relative_path, "vanished"))
            else:
                valid.append(expected_digest)

    @staticmethod
    def _digest_for_parts(parts: tuple[str, ...]) -> str | None:
        if len(parts) != 4 or parts[0] != "sha256":
            return None
        hexadecimal = parts[3]
        if _HEX_PATTERN.fullmatch(hexadecimal) is None:
            return None
        if parts[1] != hexadecimal[:2] or parts[2] != hexadecimal[2:4]:
            return None
        return f"sha256:{hexadecimal}"

    def _require_open(self) -> None:
        if self._closed:
            raise ArtifactStoreError("filesystem artifact store is closed")
