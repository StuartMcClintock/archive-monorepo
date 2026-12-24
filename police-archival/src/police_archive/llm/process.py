"""Bounded execution of one model CLI process. No shell is ever involved."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from police_archive.llm.base import ErrorCategory, LlmError

MAX_STDOUT_BYTES = 8_000_000
MAX_STDERR_BYTES = 1_000_000
GRACE_SECONDS = 2.0


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str  # For classification only. Never log or return it.


async def run_process(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path,
    timeout: float,
    stdin: bytes = b"",
    on_line: Callable[[str], None] | None = None,
) -> ProcessResult:
    """Run to completion. `on_line` sees each stdout line at once and may raise to abort."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(env),
            cwd=cwd,
            start_new_session=True,  # Its own process group, so descendants can be stopped too.
        )
    except (FileNotFoundError, PermissionError) as exc:
        raise LlmError(ErrorCategory.MISSING_EXECUTABLE) from exc
    assert process.stdin and process.stdout and process.stderr
    tasks = [
        asyncio.create_task(_feed(process.stdin, stdin)),
        asyncio.create_task(_read(process.stdout, MAX_STDOUT_BYTES, on_line)),
        asyncio.create_task(_read(process.stderr, MAX_STDERR_BYTES, None)),
    ]
    try:
        async with asyncio.timeout(timeout):
            _, stdout, stderr = await asyncio.gather(*tasks)
            returncode = await process.wait()
    except TimeoutError as exc:
        raise LlmError(ErrorCategory.TIMEOUT, "cli_timeout") from exc
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _stop_group(process)
    return ProcessResult(returncode, stdout or "", stderr or "")


async def _feed(stream: asyncio.StreamWriter, data: bytes) -> None:
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        stream.write(data)
        await stream.drain()
        stream.close()
        await stream.wait_closed()


async def _read(
    stream: asyncio.StreamReader, limit: int, on_line: Callable[[str], None] | None
) -> str:
    data = bytearray()
    done = 0
    while chunk := await stream.read(65_536):
        data += chunk
        if len(data) > limit:
            raise LlmError(ErrorCategory.CLI_FAILURE, "cli_output_too_large")
        while on_line and (end := data.find(b"\n", done)) >= 0:
            on_line(data[done:end].decode("utf-8", errors="replace"))
            done = end + 1
    if on_line and done < len(data):
        on_line(data[done:].decode("utf-8", errors="replace"))
    return data.decode("utf-8", errors="replace")


async def _stop_group(process: asyncio.subprocess.Process) -> None:
    """End the process and its children, politely first so no login file is half-written."""
    if process.returncode is None:
        _signal_group(process.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(GRACE_SECONDS):
                await process.wait()
    _signal_group(process.pid, signal.SIGKILL)
    await process.wait()


def _signal_group(pid: int, number: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, number)
