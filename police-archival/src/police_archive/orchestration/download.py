"""Streams one file into quarantine. The caller checks it, and decides what becomes of it."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from email.message import Message
from pathlib import Path

from police_archive.config import Limits
from police_archive.documents.signature import SNIFF_BYTES, FileFacts, identify
from police_archive.fetch.client import Fetched, Fetcher
from police_archive.fetch.html import url_filename
from police_archive.models import FileFormat
from police_archive.storage.quarantine import ByteBudget, Quarantine
from police_archive.util import clean_metadata


@dataclass
class Download:
    path: Path
    fetched: Fetched
    sha256: str = ""
    size: int = 0
    head: bytes = b""

    @property
    def sent_filename(self) -> str | None:
        """The server's suggested name, used only as metadata and for extension checks."""
        value = self.fetched.content_disposition
        if not value:
            return None
        message = Message()
        message["content-disposition"] = value
        try:
            name = message.get_filename()
        except (ValueError, LookupError):
            return None
        return clean_metadata(name.replace("\\", "/").rsplit("/", 1)[-1]) if name else None

    def identify(self, url: str) -> FileFormat:
        """The supported format that the bytes, every claimed name and the declared type agree on.

        Raises SignatureRejected.
        """
        names = (url_filename(url), url_filename(self.fetched.final_url), self.sent_filename)
        return identify(FileFacts(
            self.head, tuple(name for name in names if name), self.fetched.content_type
        ))


async def download(
    fetcher: Fetcher,
    quarantine: Quarantine,
    budget: ByteBudget,
    limits: Limits,
    run_id: str,
    department_id: str,
    url: str,
    etag: str | None = None,
    last_modified: str | None = None,
) -> Download:
    """Any failure removes the partial file and its budget."""
    path = quarantine.new_incoming(run_id, department_id)
    digest = hashlib.sha256()
    head = bytearray()
    size = 0
    try:
        async with fetcher.stream(
            department_id, url, "document", limits, etag, last_modified
        ) as (fetched, chunks):
            if fetched.not_modified:
                return Download(path, fetched)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(descriptor, "wb") as handle:
                async for chunk in chunks:
                    budget.take(len(chunk))
                    size += len(chunk)
                    digest.update(chunk)
                    if len(head) < SNIFF_BYTES:
                        head += chunk[: SNIFF_BYTES - len(head)]
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        budget.give_back(size)
        raise
    return Download(path, fetched, digest.hexdigest(), size, bytes(head))
