"""Small shared helpers: time, hashing and safe filesystem writes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

CHUNK = 1024 * 1024


COLLECTING_NAME = ".collecting"  # In the archive.


class UnsafePathError(ValueError):
    """A path escaped its root, or was not a plain regular file."""


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime | None = None) -> str:
    """UTC timestamp with an explicit Z suffix and second precision."""
    return (moment or utcnow()).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id() -> str:
    return f"{utcnow():%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"


def open_regular(path: Path) -> int:
    """Open for reading without following a final symlink; reject non-regular files."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise UnsafePathError(f"cannot open as regular file: {path.name}") from exc
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise UnsafePathError(f"not a regular file: {path.name}")
    return descriptor


def sha256_file(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with os.fdopen(open_regular(path), "rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def read_regular(path: Path, max_bytes: int) -> bytes:
    with os.fdopen(open_regular(path), "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise UnsafePathError(f"file exceeds {max_bytes} bytes: {path.name}")
    return data


def fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write(path: Path, chunks: Iterable[bytes], mode: int = 0o644) -> None:
    """Write to a temporary sibling, fsync, then rename into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".tmp-{secrets.token_hex(8)}"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            for chunk in chunks:
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        fsync_dir(path.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write(path, [text.encode("utf-8")])


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def copy_verified(source: Path, destination: Path, expected_sha256: str) -> int:
    """Copy a regular file atomically; fail if its bytes do not match the hash."""
    digest, size = hashlib.sha256(), 0

    def chunks() -> Iterable[bytes]:
        nonlocal size
        with os.fdopen(open_regular(source), "rb") as handle:
            while chunk := handle.read(CHUNK):
                digest.update(chunk)
                size += len(chunk)
                yield chunk
        if digest.hexdigest() != expected_sha256:
            raise UnsafePathError(f"checksum mismatch while copying {source.name}")

    atomic_write(destination, chunks())
    return size


def safe_relative(relative: str) -> PurePosixPath:
    """Validate an archive-relative path: no absolute, empty, dot or odd components."""
    path = PurePosixPath(relative)
    if (
        not relative
        or path.is_absolute()
        or "\\" in relative
        or any(ord(char) < 32 for char in relative)
        or str(path) != relative
        or any(part in ("..", ".") for part in path.parts)
    ):
        raise UnsafePathError(f"unsafe relative path: {relative!r}")
    return path


def resolve_inside(root: Path, relative: str) -> Path:
    """Join a validated relative path to root, refusing any symlinked component."""
    current = root
    for part in safe_relative(relative).parts:
        current = current / part
        if current.is_symlink():
            raise UnsafePathError(f"symlink in path: {relative!r}")
    return current


def clean_metadata(value: str | None, limit: int = 300) -> str | None:
    """Untrusted text kept only as metadata: printable, single line, bounded."""
    if value is None:
        return None
    printable = "".join(char if char.isprintable() else " " for char in value)
    collapsed = re.sub(r"\s+", " ", printable).strip()
    return collapsed[:limit] or None
