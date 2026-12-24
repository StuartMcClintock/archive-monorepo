"""Malware scanning through a local clamd socket. Every failure is fail-closed."""

from __future__ import annotations

import asyncio
import os
import struct
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from police_archive.models import ScanRecord
from police_archive.util import CHUNK, clean_metadata, iso, open_regular, utcnow

_TIMEOUT_SECONDS = 120


class ScannerError(Exception):
    """The scanner could not produce a trustworthy verdict."""


class Scanner(Protocol):
    async def check_ready(self) -> str:
        """Return the engine description, or raise ScannerError if unusable or stale."""

    async def scan(self, path: Path) -> ScanRecord:
        """Return a clean or infected record, or raise ScannerError."""


@dataclass
class ClamdScanner:
    socket_path: Path
    max_definition_age: timedelta

    async def check_ready(self) -> str:
        return self._validate_version(await self._command(b"VERSION"))

    def _validate_version(self, reply: str) -> str:
        # Example: "ClamAV 1.4.1/27500/Mon Dec 21 09:31:22 2026"
        parts = reply.split("/")
        if len(parts) != 3 or not parts[0].startswith("ClamAV"):
            raise ScannerError("clamd did not report a loaded signature database")
        try:
            built = datetime.strptime(parts[2].strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
        except ValueError as exc:
            raise ScannerError("unreadable signature database date") from exc
        if utcnow() - built > self.max_definition_age:
            raise ScannerError(f"signature database is stale: built {iso(built)}")
        return clean_metadata(reply, 200) or ""

    async def scan(self, path: Path) -> ScanRecord:
        # Freshness is part of every verdict, not only of startup.
        engine = await self.check_ready()
        reply = await self._command(b"INSTREAM", path)
        if reply == "stream: OK":
            return ScanRecord(status="clean", engine=engine, scanned_at=iso())
        if reply.startswith("stream: ") and reply.endswith(" FOUND"):
            signature = clean_metadata(reply[len("stream: ") : -len(" FOUND")], 200)
            return ScanRecord(
                status="infected", engine=engine, signature=signature, scanned_at=iso()
            )
        raise ScannerError(f"unexpected clamd reply: {clean_metadata(reply, 120)}")

    async def _command(self, command: bytes, path: Path | None = None) -> str:
        try:
            async with asyncio.timeout(_TIMEOUT_SECONDS):
                reader, writer = await asyncio.open_unix_connection(str(self.socket_path))
                try:
                    writer.write(b"z" + command + b"\0")
                    if path is not None:
                        with os.fdopen(open_regular(path), "rb") as handle:
                            while chunk := handle.read(CHUNK):
                                writer.write(struct.pack("!I", len(chunk)) + chunk)
                                await writer.drain()
                        writer.write(struct.pack("!I", 0))
                    await writer.drain()
                    reply = await reader.read(4096)
                finally:
                    writer.close()
        except (OSError, TimeoutError, ValueError) as exc:
            raise ScannerError(f"clamd unavailable: {type(exc).__name__}") from exc
        if not reply:
            raise ScannerError("clamd closed the connection without a verdict")
        return reply.rstrip(b"\0\n").decode("utf-8", errors="replace")
