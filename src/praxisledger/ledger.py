"""Public application boundary for the local PraxisLedger store."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
from praxisledger.graph_projection import (
    GraphProjectionReceipt,
    GraphProjectionState,
    GraphSnapshot,
    ProjectionPolicy,
    build_graph_snapshot,
    parse_projection_policy,
)
from praxisledger.graph_traversal import (
    TraversalRequest,
    TraversalResult,
    parse_traversal_request,
    traverse_graph,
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
from praxisledger.markdown_projection import ProjectionReceipt, publish_markdown_projection
from praxisledger.reason_projection import (
    ReasonProjectionKind,
    ReasonProjectionReceipt,
    publish_reason_projection,
)
from praxisledger.reasoning import (
    ReasoningRevisionMismatchError,
    ReasoningStorageError,
    ReasonRequest,
    ReasonResult,
    build_reason_result,
    default_reason_policy,
    parse_reason_request,
    reason_requires_traversal,
    replay_reason_result,
    traversal_request_document,
)
from praxisledger.retrieval import (
    MAX_INDEX_ENTRIES,
    MAX_INDEX_TEXT_BYTES,
    EvidenceSnapshot,
    ExactRecord,
    IndexReceipt,
    IndexState,
    LexicalIndexEntry,
    LexicalMatch,
    LexicalSource,
    RetrievalRequest,
    RetrievalResourceLimitError,
    RetrievalResult,
    RetrievalStorageError,
    SourceMetadata,
    chunk_text,
    compile_lexical_query,
    content_digest,
    exact_hit,
    is_text_media_type,
    lexical_hit,
    parse_retrieval_request,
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

    def ledger_revision(self) -> str:
        """Return a deterministic current-state logical fingerprint."""

    def evidence_snapshot(self) -> EvidenceSnapshot:
        """Return bounded canonical records captured at one revision."""

    def graph_projection_state(self) -> GraphProjectionState | None:
        """Return derived graph state without claiming freshness."""

    def replace_graph_snapshot(self, snapshot: GraphSnapshot) -> GraphProjectionReceipt:
        """Atomically replace the derived graph projection."""

    def graph_snapshot(self, graph_fingerprint: str) -> GraphSnapshot:
        """Return the current fresh graph snapshot matching the exact fingerprint."""

    def persist_reason_result(self, result: ReasonResult) -> tuple[ReasonResult, bool]:
        """Immutably store or exactly match one reasoning execution capsule."""

    def reasoning_result(self, execution_id: str) -> ReasonResult | None:
        """Return one authenticated stored reasoning execution if present."""

    def lexical_index_state(self) -> IndexState | None:
        """Return derived lexical-index state without claiming freshness."""

    def replace_lexical_index(
        self, entries: Sequence[LexicalIndexEntry], ledger_revision: str
    ) -> IndexReceipt:
        """Atomically replace the derived lexical index."""

    def retrieve_records(
        self, request: RetrievalRequest, compiled_query: str | None
    ) -> tuple[str, tuple[ExactRecord, ...], tuple[LexicalMatch, ...]]:
        """Execute exact and lexical selection in a consistent read transaction."""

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

    def ledger_revision(self) -> str:
        """Return a deterministic fingerprint of current logical ledger state."""

        return self.repository.ledger_revision()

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

    def rebuild_index(self) -> IndexReceipt:
        """Rebuild the complete derived FTS5 index for one unchanged ledger revision."""

        snapshot = self.repository.evidence_snapshot()
        entries: list[LexicalIndexEntry] = []
        indexed_bytes = 0

        def append_entry(entry: LexicalIndexEntry) -> None:
            nonlocal indexed_bytes
            indexed_bytes += len(entry.content.encode("utf-8"))
            if indexed_bytes > MAX_INDEX_TEXT_BYTES:
                raise RetrievalResourceLimitError(
                    f"lexical source text exceeds {MAX_INDEX_TEXT_BYTES} UTF-8 bytes"
                )
            entries.append(entry)
            if len(entries) > MAX_INDEX_ENTRIES:
                raise RetrievalResourceLimitError(
                    f"lexical index has more than {MAX_INDEX_ENTRIES} entries"
                )

        for artifact in snapshot.artifacts:
            if not is_text_media_type(artifact.media_type):
                continue
            try:
                raw_content = self.artifact_store.read(artifact.digest)
                text = raw_content.decode("utf-8")
            except UnicodeDecodeError as error:
                raise RetrievalStorageError(
                    f"text artifact {artifact.digest} is not valid UTF-8"
                ) from error
            except (
                ArtifactNotFoundError,
                ArtifactCorruptionError,
                ArtifactStoreError,
                OSError,
            ) as error:
                raise RetrievalStorageError(
                    f"could not read text artifact {artifact.digest} for indexing"
                ) from error
            for ordinal, content in chunk_text(text):
                append_entry(
                    LexicalIndexEntry(
                        source=LexicalSource(
                            source_ref=f"artifact:{artifact.digest}#chunk={ordinal}",
                            source_kind="artifact",
                            source_id=artifact.digest,
                            event_id=None,
                            chunk_ordinal=ordinal,
                            content_digest=content_digest(content),
                            metadata=SourceMetadata(media_type=artifact.media_type),
                        ),
                        content=content,
                    )
                )
        for event in snapshot.events:
            for observation in event.observations:
                for ordinal, content in chunk_text(observation.body):
                    append_entry(
                        LexicalIndexEntry(
                            source=LexicalSource(
                                source_ref=(
                                    f"observation:{event.event_id}:"
                                    f"{observation.observation_id}#chunk={ordinal}"
                                ),
                                source_kind="observation",
                                source_id=observation.observation_id,
                                event_id=event.event_id,
                                chunk_ordinal=ordinal,
                                content_digest=content_digest(content),
                                metadata=SourceMetadata(
                                    event_type=event.event_type,
                                    observation_kind=observation.kind,
                                ),
                            ),
                            content=content,
                        )
                    )
        entries.sort(key=lambda entry: entry.source.source_ref)
        return self.repository.replace_lexical_index(entries, snapshot.ledger_revision)

    def retrieve(self, request: RetrievalRequest | Mapping[str, object]) -> RetrievalResult:
        """Run bounded exact-then-lexical retrieval against current ledger state."""

        parsed = (
            request if isinstance(request, RetrievalRequest) else parse_retrieval_request(request)
        )
        compiled = None if parsed.lexical is None else compile_lexical_query(parsed.lexical)
        revision, exact_records, lexical_matches = self.repository.retrieve_records(
            parsed, compiled
        )
        hits = [exact_hit(record) for record in exact_records]
        hits.extend(
            lexical_hit(match, self._resolve_lexical_content(match.source))
            for match in lexical_matches
        )
        bounded = tuple(
            hit.with_rank(rank) for rank, hit in enumerate(hits[: parsed.limit], start=1)
        )
        return RetrievalResult(
            request_id=parsed.request_id,
            ledger_revision=revision,
            hits=bounded,
        )

    def project_markdown(self, ledger_revision: str, output_path: str | Path) -> ProjectionReceipt:
        """Create a deterministic Markdown evidence projection at a named revision."""

        snapshot = self.repository.evidence_snapshot()
        return publish_markdown_projection(snapshot, ledger_revision, output_path)

    def graph_projection_state(self) -> GraphProjectionState | None:
        """Return current graph identity without an implicit freshness claim."""

        return self.repository.graph_projection_state()

    def rebuild_graph(
        self, policy: ProjectionPolicy | Mapping[str, object]
    ) -> GraphProjectionReceipt:
        """Build and atomically publish a complete graph from canonical observations."""

        parsed = parse_projection_policy(
            policy.as_dict() if isinstance(policy, ProjectionPolicy) else policy
        )
        snapshot = build_graph_snapshot(self.repository.evidence_snapshot(), parsed)
        return self.repository.replace_graph_snapshot(snapshot)

    def traverse_graph(self, request: TraversalRequest | Mapping[str, object]) -> TraversalResult:
        """Traverse one exact current graph snapshot with bounded temporal semantics."""

        parsed = parse_traversal_request(
            request.as_dict() if isinstance(request, TraversalRequest) else request
        )
        snapshot = self.repository.graph_snapshot(parsed.graph_fingerprint)
        return traverse_graph(snapshot, parsed)

    def reason(self, request: ReasonRequest | Mapping[str, object]) -> ReasonResult:
        """Execute, authenticate, and immutably record one fixed rule-planned query."""

        parsed = parse_reason_request(
            request.as_dict() if isinstance(request, ReasonRequest) else request
        )
        policy = default_reason_policy()
        evidence = self.repository.evidence_snapshot()
        if evidence.ledger_revision != parsed.ledger_revision:
            raise ReasoningRevisionMismatchError(
                f"reason request names {parsed.ledger_revision}, "
                f"current ledger is {evidence.ledger_revision}"
            )
        retrieval_result = (
            None if parsed.retrieval_request is None else self.retrieve(parsed.retrieval_request)
        )
        index_fingerprint: str | None = None
        if "lexical" in parsed.query.modes:
            index_state = self.repository.lexical_index_state()
            if index_state is None or index_state.ledger_revision != parsed.ledger_revision:
                raise ReasoningStorageError("lexical index state changed during reason execution")
            index_fingerprint = index_state.index_fingerprint
        traversal_result: TraversalResult | None = None
        graph_fingerprint: str | None = None
        if reason_requires_traversal(parsed, policy):
            graph_state = self.repository.graph_projection_state()
            if graph_state is None:
                raise ReasoningStorageError("temporal graph has not been built for this ledger")
            graph_fingerprint = graph_state.graph_fingerprint
            traversal_result = self.traverse_graph(
                traversal_request_document(parsed, graph_fingerprint, policy)
            )
        result = build_reason_result(
            parsed,
            evidence,
            retrieval_result=retrieval_result,
            traversal_result=traversal_result,
            index_fingerprint=index_fingerprint,
            graph_fingerprint=graph_fingerprint,
            policy=policy,
        )
        persisted, _ = self.repository.persist_reason_result(result)
        return persisted

    def replay_reasoning(self, execution_id: str) -> ReasonResult:
        """Load and purely reproduce one immutable reasoning capsule."""

        result = self.repository.reasoning_result(execution_id)
        if result is None:
            raise ReasoningStorageError(f"reason execution does not exist: {execution_id}")
        return replay_reason_result(result)

    def project_reasoning(
        self,
        execution_id: str,
        ledger_revision: str,
        kind: ReasonProjectionKind,
        output_path: str | Path,
    ) -> ReasonProjectionReceipt:
        """Replay-check and publish one revision-bound answer projection."""

        result = self.replay_reasoning(execution_id)
        return publish_reason_projection(result, ledger_revision, kind, output_path)

    def _resolve_lexical_content(self, source: LexicalSource) -> str:
        if source.source_kind == "artifact":
            artifact = self.repository.read_artifact(source.source_id)
            if artifact is None or not is_text_media_type(artifact.media_type):
                raise RetrievalStorageError(
                    f"indexed artifact source is missing or no longer textual: {source.source_id}"
                )
            try:
                text = self.artifact_store.read(source.source_id).decode("utf-8")
            except (
                UnicodeDecodeError,
                ArtifactNotFoundError,
                ArtifactCorruptionError,
                ArtifactStoreError,
                OSError,
            ) as error:
                raise RetrievalStorageError(
                    f"could not resolve indexed artifact source {source.source_id}"
                ) from error
        else:
            if source.event_id is None:
                raise RetrievalStorageError("indexed observation source lost its event ID")
            event = self.repository.read_event(source.event_id)
            if event is None:
                raise RetrievalStorageError(f"indexed event source is missing: {source.event_id}")
            observation = next(
                (item for item in event.observations if item.observation_id == source.source_id),
                None,
            )
            if observation is None:
                raise RetrievalStorageError(
                    f"indexed observation source is missing: {source.source_ref}"
                )
            text = observation.body
        chunks = dict(chunk_text(text))
        content = chunks.get(source.chunk_ordinal)
        if content is None or content_digest(content) != source.content_digest:
            raise RetrievalStorageError(
                f"indexed source digest does not match canonical evidence: {source.source_ref}"
            )
        return content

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
