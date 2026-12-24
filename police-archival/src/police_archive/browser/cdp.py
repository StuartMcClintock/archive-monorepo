"""Chromium's DevTools protocol over a pipe. No port is opened that a page could connect to."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from typing import Any

MAX_MESSAGE_BYTES = 64_000_000
# Chromium reads commands from descriptor 3 and writes to 4. This replaces itself with Chromium.
_LAUNCH = """
import fcntl, os, sys
read, write = (fcntl.fcntl(int(n), fcntl.F_DUPFD, 10) for n in sys.argv[1:3])
os.dup2(read, 3); os.dup2(write, 4); os.closerange(5, 256)
os.execvp(sys.argv[3], sys.argv[3:])
"""

Handler = Callable[[str, dict[str, Any]], None]


class BrowserError(Exception):
    """Chromium failed, or could not load the address."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class Connection:
    """One running Chromium."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        reader: asyncio.StreamReader,
        writer: asyncio.WriteTransport,
        profile: str,
    ) -> None:
        self._process = process
        self._reader = reader
        self._writer = writer
        self._profile = profile
        self._last_id = 0
        self._waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: dict[str | None, Handler] = {}
        self._pump = asyncio.create_task(self._read())
        self.closed = False

    @classmethod
    async def launch(cls, program: str, flags: Sequence[str]) -> Connection:
        profile = tempfile.mkdtemp(prefix="chromium-")
        command_read, command_write = os.pipe()
        answer_read, answer_write = os.pipe()
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-c", _LAUNCH, str(command_read), str(answer_write),
                program, "--remote-debugging-pipe", f"--user-data-dir={profile}", *flags,
                pass_fds=(command_read, answer_write),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
            )  # Its error output goes to the container's log, where a failing sandbox shows up.
        finally:
            os.close(command_read)
            os.close(answer_write)
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(answer_read, "rb", 0)
        )
        writer, _ = await loop.connect_write_pipe(
            asyncio.BaseProtocol, os.fdopen(command_write, "wb", 0)
        )
        return cls(process, reader, writer, profile)

    def listen(self, session: str | None, handler: Handler) -> None:
        self._handlers[session] = handler

    def forget(self, session: str) -> None:
        self._handlers.pop(session, None)

    async def send(
        self, method: str, params: dict[str, Any] | None = None, session: str | None = None
    ) -> dict[str, Any]:
        if self.closed:
            raise BrowserError("browser_stopped", "Chromium is not running")
        self._last_id += 1
        number = self._last_id
        message: dict[str, Any] = {"id": number, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        answer: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[number] = answer
        self._writer.write(json.dumps(message).encode() + b"\0")
        try:
            return await answer
        finally:
            self._waiting.pop(number, None)

    async def _read(self) -> None:
        buffer = bytearray()
        try:
            while data := await self._reader.read(1 << 18):
                buffer += data
                if b"\0" in data:
                    *messages, rest = bytes(buffer).split(b"\0")
                    buffer = bytearray(rest)
                    for message in messages:
                        self._dispatch(json.loads(message))
                if len(buffer) > MAX_MESSAGE_BYTES:
                    break
        except (OSError, ValueError):
            pass
        finally:
            self.closed = True
            for answer in self._waiting.values():
                if not answer.done():
                    answer.set_exception(BrowserError("browser_stopped", "Chromium stopped"))
            for handler in list(self._handlers.values()):
                handler("Inspector.detached", {"reason": "Chromium stopped"})

    def _dispatch(self, message: dict[str, Any]) -> None:
        if "id" in message:
            answer = self._waiting.get(message["id"])
            if answer and not answer.done():
                if "error" in message:
                    detail = str(message["error"].get("message"))[:200]
                    answer.set_exception(BrowserError("browser_command_failed", detail))
                else:
                    answer.set_result(message.get("result", {}))
        elif handler := self._handlers.get(message.get("sessionId")):
            handler(message["method"], message.get("params", {}))

    async def close(self) -> None:
        self.closed = True
        with contextlib.suppress(ProcessLookupError):
            self._process.kill()
        await self._process.wait()
        self._pump.cancel()
        await asyncio.gather(self._pump, return_exceptions=True)
        self._writer.close()
        shutil.rmtree(self._profile, ignore_errors=True)
