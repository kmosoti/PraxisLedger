"""Public application boundary for the local PraxisLedger store."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self

from praxisledger.artifacts import (
    ArtifactCorruptionError,
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactStoreError,
    ArtifactTooLargeError,
    FilesystemArtifactStore,
)
from praxisledger.ingestion import (
    ArtifactRecord,
    EvidenceEventRecord,
    IngestionConflictError,
    IngestionPayloadTooLargeError,
    IngestionStorageError,
    IngestReceipt,
    MissingReferenceError,
    validate_artifact_input,
    validate_event_document,
)


@dataclass(frozen=True, slots=True)
class LedgerSettings:
    """Security-sensitive SQLite settings read back from an open repository."""

    journal_mode: str
    foreign_keys: bool
    trusted_schema: bool
    mmap_size: int
    busy_timeout_ms: int
    defensive: bool | None
    load_extension_enabled: bool | None


class LedgerRepository(Protocol):
    """Typed persistence port used by the embedded application boundary."""

    @property
    def path(self) -> Path:
        """Return the canonical database path."""

    @property
    def schema_version(self) -> int:
        """Return the current applied storage schema version."""

    def settings(self) -> LedgerSettings:
        """Read back security-sensitive connection settings."""

    def schema_fingerprint(self) -> str:
        """Return a deterministic fingerprint of the installed schema."""

    def integrity_check(self) -> tuple[str, ...]:
        """Return deterministic integrity diagnostics."""

    def read_artifact(self, digest: str) -> ArtifactRecord | None:
        """Return canonical artifact metadata if present."""

    def persist_artifact(self, record: ArtifactRecord) -> tuple[ArtifactRecord, bool]:
        """Insert or compare canonical artifact metadata transactionally."""

    def read_event(self, event_id: str) -> EvidenceEventRecord | None:
        """Return a canonical evidence event if present."""

    def persist_event(self, record: EvidenceEventRecord) -> tuple[EvidenceEventRecord, bool]:
        """Insert or compare one complete canonical event transactionally."""

    def close(self) -> None:
        """Close repository resources."""


@dataclass(slots=True)
class Ledger:
    """Embedded SDK handle for one local application directory."""

    repository: LedgerRepository
    artifact_store: ArtifactStore

    @classmethod
    def open(cls, application_directory: str | Path, *, busy_timeout_ms: int = 5_000) -> Self:
        """Create or migrate the default local store and return an SDK handle."""

        root = Path(application_directory)
        if root.is_symlink():
            raise ValueError(f"application directory must not be a symlink: {root}")
        if root.exists() and not root.is_dir():
            raise NotADirectoryError(root)

        from praxisledger.sqlite_ledger import SQLiteLedgerRepository

        repository = SQLiteLedgerRepository.open(
            root / "ledger.sqlite3", busy_timeout_ms=busy_timeout_ms
        )
        try:
            artifact_store = FilesystemArtifactStore.open(root / "artifacts")
        except BaseException:
            repository.close()
            raise
        return cls(repository=repository, artifact_store=artifact_store)

    @property
    def database_path(self) -> Path:
        """Return the local database path without exposing a SQL connection."""

        return self.repository.path

    @property
    def schema_version(self) -> int:
        """Return the applied storage schema version."""

        return self.repository.schema_version

    @property
    def artifact_root(self) -> Path:
        """Return the immutable artifact-store root for diagnostics."""

        return self.artifact_store.root

    def settings(self) -> LedgerSettings:
        """Return security-sensitive settings read back from SQLite."""

        return self.repository.settings()

    def schema_fingerprint(self) -> str:
        """Return the installed storage schema fingerprint."""

        return self.repository.schema_fingerprint()

    def integrity_check(self) -> tuple[str, ...]:
        """Return integrity and foreign-key diagnostics."""

        return self.repository.integrity_check()

    def ingest_artifact(self, document: Mapping[str, object], content: bytes) -> IngestReceipt:
        """Validate, publish, and transactionally register one immutable artifact."""

        record = validate_artifact_input(
            document,
            content,
            max_artifact_bytes=self.artifact_store.max_artifact_bytes,
        )
        existing = self.repository.read_artifact(record.digest)
        if existing is not None and existing != record:
            raise IngestionConflictError(
                f"artifact digest {record.digest!r} already has different metadata"
            )
        try:
            stored = self.artifact_store.put(content)
        except ArtifactTooLargeError as error:
            raise IngestionPayloadTooLargeError(str(error)) from error
        except (ArtifactCorruptionError, ArtifactStoreError, OSError) as error:
            raise IngestionStorageError(
                f"could not publish or verify artifact bytes for {record.digest}"
            ) from error
        persisted, metadata_created = self.repository.persist_artifact(record)
        if stored.created and metadata_created:
            disposition = "created"
        elif not stored.created and not metadata_created:
            disposition = "existing"
        else:
            disposition = "recovered"
        return IngestReceipt(operation="artifact", disposition=disposition, record=persisted)

    def ingest_event(self, document: Mapping[str, object]) -> IngestReceipt:
        """Validate and atomically append one evidence event and its inline observations."""

        record = validate_event_document(document)
        for digest in record.artifact_digests:
            try:
                self.artifact_store.read(digest)
            except ArtifactNotFoundError as error:
                raise MissingReferenceError(
                    f"event references artifact bytes that are missing: {digest}"
                ) from error
            except (ArtifactCorruptionError, ArtifactStoreError, OSError) as error:
                raise IngestionStorageError(
                    f"could not verify referenced artifact bytes: {digest}"
                ) from error
        persisted, created = self.repository.persist_event(record)
        return IngestReceipt(
            operation="evidence_event",
            disposition="created" if created else "existing",
            record=persisted,
        )

    def close(self) -> None:
        """Close both adapters, attempting each even if the other fails."""

        errors: list[BaseException] = []
        for resource in (self.artifact_store, self.repository):
            try:
                resource.close()
            except BaseException as error:
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("could not close ledger resources", errors)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
