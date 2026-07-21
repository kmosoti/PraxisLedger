import concurrent.futures
import hashlib
import json
import os
import random
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import praxisledger.artifacts as artifacts_module
from praxisledger.artifacts import (
    ArtifactAuditLimitError,
    ArtifactCorruptionError,
    ArtifactNotFoundError,
    ArtifactStoreError,
    ArtifactTooLargeError,
    FilesystemArtifactStore,
    InvalidArtifactDigestError,
    UnsafeArtifactPathError,
    digest_bytes,
    validate_artifact_digest,
)


def _digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


_PROCESS_PUT_SCRIPT = textwrap.dedent(
    """
    import json
    import sys

    from praxisledger.artifacts import FilesystemArtifactStore

    with FilesystemArtifactStore.open(sys.argv[1]) as store:
        receipt = store.put(bytes.fromhex(sys.argv[2]))
    print(json.dumps({"created": receipt.created, "digest": receipt.digest}))
    """
)

_CRASH_DURING_PUT_SCRIPT = textwrap.dedent(
    """
    import os
    import sys

    import praxisledger.artifacts as artifacts_module
    from praxisledger.artifacts import FilesystemArtifactStore

    def crash_before_publish(*_args, **_kwargs):
        os._exit(23)

    artifacts_module.os.link = crash_before_publish
    with FilesystemArtifactStore.open(sys.argv[1]) as store:
        store.put(bytes.fromhex(sys.argv[2]))
    """
)


def test_put_read_and_deduplicate_original_bytes(tmp_path: Path) -> None:
    payload = b"immutable evidence\n"
    expected_digest = _digest(payload)

    with FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        first = store.put(payload)
        second = store.put(payload)

        assert first.digest == expected_digest
        assert first.byte_size == len(payload)
        assert first.original_byte_size == len(payload)
        assert first.stored_byte_size == len(payload)
        assert first.storage_encoding == "identity"
        assert first.created is True
        assert second.digest == expected_digest
        assert second.created is False
        assert store.read(expected_digest) == payload
        assert store.max_artifact_bytes > len(payload)
        assert store.path_for(expected_digest) == (
            store.root
            / "sha256"
            / expected_digest[7:9]
            / expected_digest[9:11]
            / expected_digest[7:]
        )
        assert store.path_for(expected_digest).stat().st_mode & 0o777 == 0o600

    assert (tmp_path / "artifacts").stat().st_mode & 0o777 == 0o700


def test_empty_artifact_and_digest_helpers_are_deterministic(tmp_path: Path) -> None:
    expected = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    assert digest_bytes(b"") == expected
    assert validate_artifact_digest(expected) == expected

    with FilesystemArtifactStore.open(tmp_path / "artifacts", max_artifact_bytes=0) as store:
        assert store.put(b"").digest == expected
        assert store.read(expected) == b""


def test_bounded_byte_samples_round_trip_with_canonical_identity(tmp_path: Path) -> None:
    generator = random.Random(20_260_721)
    samples = tuple(
        bytes(generator.getrandbits(8) for _ in range(size))
        for size in (*range(0, 65), 127, 128, 255, 256, 1_024)
    )

    with FilesystemArtifactStore.open(tmp_path / "artifacts", max_artifact_bytes=1_024) as store:
        for sample in samples:
            receipt = store.put(sample)
            assert receipt.digest == _digest(sample)
            assert store.read(receipt.digest) == sample


@pytest.mark.parametrize(
    "digest",
    [
        "",
        "sha256:abc",
        "sha256:" + ("A" * 64),
        "sha512:" + ("a" * 64),
        "sha256:" + ("a" * 63) + "/",
        "../../etc/passwd",
        "sha256:" + ("a" * 64) + "trailing",
    ],
)
def test_rejects_malformed_digest_without_path_access(tmp_path: Path, digest: str) -> None:
    with FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        with pytest.raises(InvalidArtifactDigestError):
            store.read(digest)
        with pytest.raises(InvalidArtifactDigestError):
            store.path_for(digest)


def test_rejects_invalid_input_types_and_limits(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="must be an integer"):
        FilesystemArtifactStore.open(tmp_path / "bool-limit", max_artifact_bytes=True)
    with pytest.raises(ValueError, match="non-negative"):
        FilesystemArtifactStore.open(tmp_path / "negative-limit", max_artifact_bytes=-1)
    with pytest.raises(TypeError, match="max_audit_entries must be an integer"):
        FilesystemArtifactStore.open(tmp_path / "bool-audit-limit", max_audit_entries=True)
    with pytest.raises(ValueError, match="max_audit_entries must be positive"):
        FilesystemArtifactStore.open(tmp_path / "zero-audit-limit", max_audit_entries=0)
    with pytest.raises(TypeError, match="max_audit_bytes must be an integer"):
        FilesystemArtifactStore.open(tmp_path / "bool-audit-byte-limit", max_audit_bytes=True)
    with pytest.raises(ValueError, match="max_audit_bytes must be non-negative"):
        FilesystemArtifactStore.open(tmp_path / "negative-audit-byte-limit", max_audit_bytes=-1)
    with pytest.raises(TypeError, match="must be a string"):
        validate_artifact_digest(cast(Any, 123))
    with pytest.raises(TypeError, match="must be bytes"):
        digest_bytes(cast(Any, bytearray(b"data")))

    with (
        FilesystemArtifactStore.open(tmp_path / "artifacts") as store,
        pytest.raises(TypeError, match="must be bytes"),
    ):
        store.put(cast(Any, bytearray(b"data")))


def test_rejects_oversized_put_and_oversized_stored_file(tmp_path: Path) -> None:
    payload = b"12345"
    expected_digest = _digest(payload)
    with FilesystemArtifactStore.open(tmp_path / "artifacts", max_artifact_bytes=4) as store:
        with pytest.raises(ArtifactTooLargeError, match="limit is 4"):
            store.put(payload)

        artifact_path = store.path_for(expected_digest)
        artifact_path.parent.mkdir(parents=True)
        artifact_path.write_bytes(payload)
        with pytest.raises(ArtifactTooLargeError, match="limit is 4"):
            store.read(expected_digest)


def test_detects_corruption_and_never_replaces_existing_bytes(tmp_path: Path) -> None:
    payload = b"canonical"
    with FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        receipt = store.put(payload)
        artifact_path = store.path_for(receipt.digest)
        artifact_path.write_bytes(b"tampered")

        with pytest.raises(ArtifactCorruptionError, match="digest mismatch"):
            store.read(receipt.digest)
        with pytest.raises(ArtifactCorruptionError, match="digest mismatch"):
            store.put(payload)
        assert artifact_path.read_bytes() == b"tampered"


def test_rejects_symlinked_root_shard_and_artifact(tmp_path: Path) -> None:
    actual_root = tmp_path / "actual"
    actual_root.mkdir()
    linked_root = tmp_path / "linked"
    linked_root.symlink_to(actual_root, target_is_directory=True)
    with pytest.raises(UnsafeArtifactPathError, match="must not traverse a symlink"):
        FilesystemArtifactStore.open(linked_root)

    parent_link = tmp_path / "parent-link"
    parent_link.symlink_to(actual_root, target_is_directory=True)
    with pytest.raises(UnsafeArtifactPathError, match="must not traverse a symlink"):
        FilesystemArtifactStore.open(parent_link / "nested")

    payload = b"symlink target"
    expected_digest = _digest(payload)
    outside = tmp_path / "outside"
    outside.mkdir()
    with FilesystemArtifactStore.open(tmp_path / "shard-store") as store:
        algorithm = store.root / "sha256"
        algorithm.mkdir()
        (algorithm / expected_digest[7:9]).symlink_to(outside, target_is_directory=True)
        with pytest.raises(UnsafeArtifactPathError, match="safe directory"):
            store.put(payload)

    target = tmp_path / "target"
    target.write_bytes(b"do not replace")
    with FilesystemArtifactStore.open(tmp_path / "file-store") as store:
        artifact_path = store.path_for(expected_digest)
        artifact_path.parent.mkdir(parents=True)
        artifact_path.symlink_to(target)
        with pytest.raises(UnsafeArtifactPathError, match="symlink or unsafe"):
            store.read(expected_digest)
        with pytest.raises(UnsafeArtifactPathError, match="symlink or unsafe"):
            store.put(payload)
        assert target.read_bytes() == b"do not replace"


def test_rejects_missing_non_regular_and_closed_access(tmp_path: Path) -> None:
    expected_digest = _digest(b"missing")
    store = FilesystemArtifactStore.open(tmp_path / "artifacts")
    with pytest.raises(ArtifactNotFoundError):
        store.read(expected_digest)

    missing_path = store.path_for(expected_digest)
    missing_path.parent.mkdir(parents=True)
    with pytest.raises(ArtifactNotFoundError):
        store.read(expected_digest)

    artifact_path = missing_path
    artifact_path.mkdir(parents=True)
    with pytest.raises(UnsafeArtifactPathError, match="not a regular file"):
        store.read(expected_digest)

    store.close()
    store.close()
    with pytest.raises(ArtifactStoreError, match="closed"):
        store.put(b"data")
    with pytest.raises(ArtifactStoreError, match="closed"):
        store.read(expected_digest)
    with pytest.raises(ArtifactStoreError, match="closed"):
        store.audit()

    regular_file = tmp_path / "regular-file"
    regular_file.write_bytes(b"not a directory")
    with pytest.raises(NotADirectoryError):
        FilesystemArtifactStore.open(regular_file)


def test_canonical_fifo_never_blocks_read_put_or_audit(tmp_path: Path) -> None:
    payload = b"fifo collision"
    expected_digest = _digest(payload)

    with FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        artifact_path = store.path_for(expected_digest)
        artifact_path.parent.mkdir(parents=True)
        os.mkfifo(artifact_path)

        with pytest.raises(UnsafeArtifactPathError, match="not a regular file"):
            store.read(expected_digest)
        with pytest.raises(UnsafeArtifactPathError, match="not a regular file"):
            store.put(payload)

        audit = store.audit()

    assert [(finding.path, finding.reason) for finding in audit.corrupt] == [
        (str(artifact_path.relative_to(store.root)), "non-regular-file")
    ]
    assert artifact_path.is_fifo()


def test_concurrent_identical_writes_publish_exactly_once(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    payload = b"concurrent immutable evidence" * 1024

    def publish(_: int) -> tuple[str, bool]:
        with FilesystemArtifactStore.open(root) as store:
            receipt = store.put(payload)
            return receipt.digest, receipt.created

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(publish, range(24)))

    assert {digest for digest, _ in results} == {_digest(payload)}
    assert sum(created for _, created in results) == 1
    with FilesystemArtifactStore.open(root) as store:
        assert store.read(_digest(payload)) == payload
        assert [path.name for path in store.path_for(_digest(payload)).parent.iterdir()] == [
            _digest(payload)[7:]
        ]


def test_separate_processes_publish_exactly_once_without_partial_content(tmp_path: Path) -> None:
    root = tmp_path / "process-artifacts"
    payload = b"separate-process immutable evidence" * 128
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", _PROCESS_PUT_SCRIPT, str(root), payload.hex()],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    results: list[dict[str, object]] = []
    try:
        for process in processes:
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode == 0, stderr
            results.append(json.loads(stdout))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()

    assert {result["digest"] for result in results} == {_digest(payload)}
    assert sum(result["created"] is True for result in results) == 1
    with FilesystemArtifactStore.open(root) as store:
        assert store.read(_digest(payload)) == payload


def test_close_waits_for_an_inflight_operation_on_the_same_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilesystemArtifactStore.open(tmp_path / "artifacts")
    payload = b"close synchronization"
    read_started = threading.Event()
    allow_read = threading.Event()
    close_started = threading.Event()
    real_read_at = store._read_at

    def paused_read(parent_fd: int, name: str, digest: str) -> bytes:
        read_started.set()
        assert allow_read.wait(timeout=5)
        return real_read_at(parent_fd, name, digest)

    def close_store() -> None:
        close_started.set()
        store.close()

    monkeypatch.setattr(store, "_read_at", paused_read)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            put_future = executor.submit(store.put, payload)
            assert read_started.wait(timeout=5)
            close_future = executor.submit(close_store)
            assert close_started.wait(timeout=5)
            assert not close_future.done()

            allow_read.set()
            receipt = put_future.result(timeout=5)
            close_future.result(timeout=5)

        assert receipt.digest == _digest(payload)
        with pytest.raises(ArtifactStoreError, match="closed"):
            store.read(receipt.digest)
    finally:
        allow_read.set()
        store.close()


def test_abrupt_process_exit_preserves_incomplete_evidence_and_safe_retry(tmp_path: Path) -> None:
    root = tmp_path / "interrupted-artifacts"
    payload = b"crash before immutable publication"
    interrupted = subprocess.run(
        [sys.executable, "-c", _CRASH_DURING_PUT_SCRIPT, str(root), payload.hex()],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert interrupted.returncode == 23

    with FilesystemArtifactStore.open(root) as store:
        before_retry = store.audit()
        assert [finding.reason for finding in before_retry.incomplete] == ["incomplete-write"]
        with pytest.raises(ArtifactNotFoundError):
            store.read(_digest(payload))

        receipt = store.put(payload)
        assert receipt.created is True
        assert store.read(receipt.digest) == payload
        after_retry = store.audit()

    assert after_retry.valid == (_digest(payload),)
    assert after_retry.incomplete == before_retry.incomplete
    for finding in after_retry.incomplete:
        assert (root / finding.path).exists()


def test_created_directories_and_publication_are_fsynced_to_their_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, int | None]] = []
    real_fsync = os.fsync
    real_link = os.link
    real_mkdir = os.mkdir
    real_unlink = os.unlink

    def record_mkdir(
        path: Any,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> None:
        real_mkdir(path, mode, dir_fd=dir_fd)
        events.append(("mkdir", dir_fd))

    def record_fsync(descriptor: int) -> None:
        events.append(("fsync", descriptor))
        real_fsync(descriptor)

    def record_link(
        source: Any,
        destination: Any,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        real_link(
            source,
            destination,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )
        events.append(("link", dst_dir_fd))

    def record_unlink(path: Any, *, dir_fd: int | None = None) -> None:
        real_unlink(path, dir_fd=dir_fd)
        events.append(("unlink", dir_fd))

    monkeypatch.setattr(artifacts_module.os, "mkdir", record_mkdir)
    monkeypatch.setattr(artifacts_module.os, "fsync", record_fsync)
    monkeypatch.setattr(artifacts_module.os, "link", record_link)
    monkeypatch.setattr(artifacts_module.os, "unlink", record_unlink)

    with FilesystemArtifactStore.open(tmp_path / "durable" / "artifacts") as store:
        store.put(b"durable publication")

    durable_events = {"link", "mkdir", "unlink"}
    for index, event in enumerate(events):
        if event[0] in durable_events:
            assert events[index + 1] == ("fsync", event[1])


def test_audit_reports_anomalies_without_deleting_evidence(tmp_path: Path) -> None:
    with FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        valid = store.put(b"valid")
        corrupt = store.put(b"corrupt later")
        corrupt_path = store.path_for(corrupt.digest)
        corrupt_path.write_bytes(b"changed")

        temporary = corrupt_path.parent / ".tmp-interrupted"
        temporary.write_bytes(b"partial")
        orphan = store.root / "loose.bin"
        orphan.write_bytes(b"orphan")
        named_pipe = store.root / "incomplete.pipe"
        os.mkfifo(named_pipe)

        audit = store.audit()

        assert audit.valid == (valid.digest,)
        assert [(finding.path, finding.reason) for finding in audit.corrupt] == [
            (str(corrupt_path.relative_to(store.root)), "digest-mismatch")
        ]
        assert [(finding.path, finding.reason) for finding in audit.incomplete] == [
            (str(temporary.relative_to(store.root)), "incomplete-write")
        ]
        assert [(finding.path, finding.reason) for finding in audit.orphaned] == [
            ("incomplete.pipe", "non-regular-file"),
            ("loose.bin", "non-canonical-path"),
        ]
        assert corrupt_path.exists()
        assert temporary.exists()
        assert orphan.exists()
        assert named_pipe.exists()


def test_audit_entry_limit_fails_closed_without_deleting_evidence(tmp_path: Path) -> None:
    root = tmp_path / "bounded-audit"
    root.mkdir()
    root.chmod(0o700)
    files = tuple(root / f"orphan-{index}" for index in range(3))
    for path in files:
        path.write_bytes(path.name.encode())

    with FilesystemArtifactStore.open(root, max_audit_entries=2) as store:
        assert store.max_audit_entries == 2
        with pytest.raises(ArtifactAuditLimitError, match="exceeded entry limit 2"):
            store.audit()

    assert all(path.exists() for path in files)


def test_audit_byte_limit_bounds_aggregate_hashing_without_deleting_evidence(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bounded-byte-audit"
    with FilesystemArtifactStore.open(root, max_audit_bytes=4) as store:
        receipts = (store.put(b"abc"), store.put(b"def"))
        assert store.max_audit_bytes == 4

        with pytest.raises(ArtifactAuditLimitError, match="exceeded byte limit 4"):
            store.audit()

        assert all(store.path_for(receipt.digest).exists() for receipt in receipts)

    with FilesystemArtifactStore.open(tmp_path / "zero-byte-audit", max_audit_bytes=0) as store:
        assert store.audit().valid == ()


def test_audit_byte_limit_charges_digest_mismatches(tmp_path: Path) -> None:
    root = tmp_path / "bounded-corrupt-audit"
    expected_digests = (_digest(b"expected-one"), _digest(b"expected-two"))

    with FilesystemArtifactStore.open(root, max_audit_bytes=4) as store:
        corrupt_paths = tuple(store.path_for(digest) for digest in expected_digests)
        for path, payload in zip(corrupt_paths, (b"bad", b"ugh"), strict=True):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

        with pytest.raises(ArtifactAuditLimitError, match="exceeded byte limit 4"):
            store.audit()

        assert all(path.exists() for path in corrupt_paths)

    with FilesystemArtifactStore.open(root, max_audit_bytes=6) as store:
        assert len(store.audit().corrupt) == 2


def test_open_rejects_non_private_or_foreign_owned_existing_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "existing-root"
    root.mkdir(mode=0o700)
    root.chmod(0o750)
    with pytest.raises(UnsafeArtifactPathError, match="private mode 0700"):
        FilesystemArtifactStore.open(root)

    root.chmod(0o700)
    real_fstat = os.fstat

    def foreign_owned_fstat(descriptor: int) -> SimpleNamespace:
        result = real_fstat(descriptor)
        return SimpleNamespace(st_mode=result.st_mode, st_uid=result.st_uid + 1)

    monkeypatch.setattr(artifacts_module.os, "fstat", foreign_owned_fstat)
    with pytest.raises(UnsafeArtifactPathError, match="owned by effective user"):
        FilesystemArtifactStore.open(root)


def test_failed_temporary_write_and_publish_leave_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "artifacts"
    payload = b"failure-safe"
    expected_path: Path
    with FilesystemArtifactStore.open(root) as store:
        expected_path = store.path_for(_digest(payload))
        monkeypatch.setattr(artifacts_module.os, "write", lambda _fd, _data: 0)
        with pytest.raises(ArtifactStoreError, match="made no progress"):
            store.put(payload)
        assert list(expected_path.parent.iterdir()) == []

    monkeypatch.undo()
    with FilesystemArtifactStore.open(root) as store:
        expected_path = store.path_for(_digest(payload))

        def interrupt_link(
            source: str,
            _destination: str,
            *,
            src_dir_fd: int,
            dst_dir_fd: int,
            follow_symlinks: bool,
        ) -> None:
            assert dst_dir_fd == src_dir_fd
            assert follow_symlinks is False
            os.unlink(source, dir_fd=src_dir_fd)
            raise OSError("simulated interrupted publication")

        monkeypatch.setattr(artifacts_module.os, "link", interrupt_link)
        with pytest.raises(OSError, match="interrupted publication"):
            store.put(payload)
        assert list(expected_path.parent.iterdir()) == []


def test_open_wraps_descriptor_failure_as_unsafe_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "artifacts"
    real_open = os.open

    def deny_root_open(
        path: Any,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if dir_fd is not None and path == root.name:
            raise PermissionError("simulated denial")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(artifacts_module.os, "open", deny_root_open)
    with pytest.raises(UnsafeArtifactPathError, match="must not traverse"):
        FilesystemArtifactStore.open(root)


def test_descriptor_walk_rejects_component_swap_without_target_side_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    safe_parent = tmp_path / "safe-parent"
    safe_parent.mkdir()
    victim = safe_parent / "victim"
    outside = tmp_path / "outside"
    outside.mkdir()
    root = victim / "must-not-exist"
    real_open = os.open
    swapped = False

    def swap_component_before_open(
        path: Any,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal swapped
        if path == "victim" and dir_fd is not None and not swapped:
            swapped = True
            victim.rename(safe_parent / "original-victim")
            victim.symlink_to(outside, target_is_directory=True)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(artifacts_module.os, "open", swap_component_before_open)
    with pytest.raises(UnsafeArtifactPathError, match="must not traverse"):
        FilesystemArtifactStore.open(root)

    assert swapped is True
    assert not (outside / "must-not-exist").exists()


def test_read_enforces_bound_when_file_grows_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"12345"
    expected_digest = _digest(payload)
    with FilesystemArtifactStore.open(tmp_path / "artifacts", max_artifact_bytes=4) as store:
        artifact_path = store.path_for(expected_digest)
        artifact_path.parent.mkdir(parents=True)
        artifact_path.write_bytes(payload)
        real_fstat = os.fstat

        def stale_fstat(descriptor: int) -> SimpleNamespace:
            result = real_fstat(descriptor)
            return SimpleNamespace(st_mode=result.st_mode, st_size=0)

        monkeypatch.setattr(artifacts_module.os, "fstat", stale_fstat)
        with pytest.raises(ArtifactTooLargeError, match="exceeds limit 4"):
            store.read(expected_digest)


def test_audit_classifies_symlinks_oversize_and_noncanonical_layouts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "artifacts"
    expected_digest = _digest(b"12345")
    symlink_digest = _digest(b"linked")
    with FilesystemArtifactStore.open(root, max_artifact_bytes=4) as store:
        oversized = store.path_for(expected_digest)
        oversized.parent.mkdir(parents=True)
        oversized.write_bytes(b"12345")

        target = tmp_path / "target"
        target.write_bytes(b"target")
        linked = store.path_for(symlink_digest)
        linked.parent.mkdir(parents=True)
        linked.symlink_to(target)
        (store.root / "loose-link").symlink_to(target)

        misplaced = store.root / "sha256" / "00" / "00" / expected_digest[7:]
        misplaced.parent.mkdir(parents=True)
        misplaced.write_bytes(b"12345")
        malformed = store.root / "sha256" / "aa" / "bb" / "not-a-digest"
        malformed.parent.mkdir(parents=True)
        malformed.write_bytes(b"data")

        audit = store.audit()

    assert {finding.reason for finding in audit.corrupt} == {"oversized", "symbolic-link"}
    assert {finding.reason for finding in audit.orphaned} == {
        "non-canonical-path",
        "symbolic-link",
    }


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (UnsafeArtifactPathError("race"), "unsafe-file"),
        (ArtifactNotFoundError("race"), "vanished"),
    ],
)
def test_audit_records_read_races(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    reason: str,
) -> None:
    with FilesystemArtifactStore.open(tmp_path / reason) as store:
        receipt = store.put(b"race")

        def fail_verification(
            _parent_fd: int, _name: str, _digest: str, _bytes_seen: list[int]
        ) -> int:
            raise failure

        monkeypatch.setattr(store, "_verify_at", fail_verification)
        assert [finding.reason for finding in store.audit().corrupt] == [reason]
        assert store.path_for(receipt.digest).exists()


def test_audit_records_directory_open_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with FilesystemArtifactStore.open(tmp_path / "artifacts") as store:
        blocked = store.root / "blocked"
        blocked.mkdir()
        real_open = os.open

        def fail_blocked_directory(
            path: Any,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            if path == "blocked" and dir_fd is not None:
                raise PermissionError("simulated directory race")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(artifacts_module.os, "open", fail_blocked_directory)
        assert [(finding.path, finding.reason) for finding in store.audit().orphaned] == [
            ("blocked", "unsafe-directory")
        ]
