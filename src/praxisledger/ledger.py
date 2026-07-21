"""Public application boundary for the local PraxisLedger store."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Protocol, Self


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

    def close(self) -> None:
        """Close repository resources."""


@dataclass(slots=True)
class Ledger:
    """Embedded SDK handle for one local application directory."""

    repository: LedgerRepository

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
        return cls(repository=repository)

    @property
    def database_path(self) -> Path:
        """Return the local database path without exposing a SQL connection."""

        return self.repository.path

    @property
    def schema_version(self) -> int:
        """Return the applied storage schema version."""

        return self.repository.schema_version

    def settings(self) -> LedgerSettings:
        """Return security-sensitive settings read back from SQLite."""

        return self.repository.settings()

    def schema_fingerprint(self) -> str:
        """Return the installed storage schema fingerprint."""

        return self.repository.schema_fingerprint()

    def integrity_check(self) -> tuple[str, ...]:
        """Return integrity and foreign-key diagnostics."""

        return self.repository.integrity_check()

    def close(self) -> None:
        """Close the underlying repository."""

        self.repository.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
