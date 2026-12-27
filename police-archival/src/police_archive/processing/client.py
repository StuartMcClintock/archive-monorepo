"""Collector side of the processor spool. Processor output is treated as untrusted."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from police_archive.models import ExtractionStatus, FileFormat
from police_archive.processing.protocol import (
    HEARTBEAT_FILE,
    MAX_RESULT_JSON,
    RESULT_FILE,
    ProcessorJob,
    ProcessorOutput,
    ProcessorResult,
)
from police_archive.util import (
    UnsafePathError,
    atomic_write_json,
    read_regular,
    sha256_file,
    utcnow,
)


class ProcessorError(Exception):
    """No trustworthy answer from the processor; the file stays unreleased."""


@dataclass
class ExtractedFile:
    path: Path
    name: str
    size: int
    sha256: str


@dataclass
class ExtractionResult:
    status: ExtractionStatus
    detail: str | None = None
    files: list[ExtractedFile] = field(default_factory=list)


class Extractor(Protocol):
    def process(
        self, source: Path, file_format: FileFormat, sha256: str, size: int, preview: bool = False
    ) -> Any:
        """Async context manager yielding an ExtractionResult; its files expire on exit."""


class _Heartbeat(BaseModel):
    at: datetime
    network_interfaces: list[str]


class SpoolExtractor:
    def __init__(
        self,
        quarantine_dir: Path,
        staging_dir: Path,
        timeout_seconds: float,
        poll_seconds: float = 0.5,
    ) -> None:
        self._quarantine = quarantine_dir
        self._jobs = staging_dir / "jobs"
        self._results = staging_dir / "results"
        self._timeout = timeout_seconds
        self._poll = poll_seconds

    def check_ready(self, max_age_seconds: float = 600) -> None:
        # The loop is single-threaded, so a heartbeat can be one worker timeout old.
        try:
            heartbeat = _Heartbeat.model_validate_json(
                read_regular(self._results / HEARTBEAT_FILE, MAX_RESULT_JSON)
            )
            age = (utcnow() - heartbeat.at).total_seconds()
        except (UnsafePathError, ValidationError, TypeError) as exc:
            raise ProcessorError("no valid processor heartbeat") from exc
        if age > max_age_seconds:
            raise ProcessorError(f"processor heartbeat is {int(age)}s old")

    @asynccontextmanager
    async def process(
        self, source: Path, file_format: FileFormat, sha256: str, size: int, preview: bool = False
    ) -> AsyncIterator[ExtractionResult]:
        job = ProcessorJob(
            job_id=secrets.token_hex(16),
            format=file_format,
            sha256=sha256,
            size=size,
            input_path=source.relative_to(self._quarantine).as_posix(),
            preview=preview,
        )
        job_path = self._jobs / f"{job.job_id}.json"
        atomic_write_json(job_path, job.model_dump(mode="json"))
        try:
            yield await self._await_result(job)
        finally:
            # Withdrawing the job tells the processor to delete its results.
            job_path.unlink(missing_ok=True)

    async def _await_result(self, job: ProcessorJob) -> ExtractionResult:
        directory = self._results / job.job_id
        try:
            async with asyncio.timeout(self._timeout):
                while not directory.exists():
                    await asyncio.sleep(self._poll)
        except TimeoutError as exc:
            raise ProcessorError("processor did not answer in time") from exc
        try:
            if directory.is_symlink():
                raise UnsafePathError("result directory is a symlink")
            result = ProcessorResult.model_validate_json(
                read_regular(directory / RESULT_FILE, MAX_RESULT_JSON)
            )
            if result.job_id != job.job_id or result.input_sha256 != job.sha256:
                raise UnsafePathError("result does not match the job")
            files = [self._verify(directory, output) for output in result.outputs]
        except (UnsafePathError, ValidationError) as exc:
            raise ProcessorError(f"invalid processor result: {type(exc).__name__}") from exc
        return ExtractionResult(status=result.status, detail=result.detail, files=files)

    def _verify(self, directory: Path, output: ProcessorOutput) -> ExtractedFile:
        path = directory / output.name
        if sha256_file(path) != (output.sha256, output.size):
            raise UnsafePathError(f"output does not match its manifest: {output.name}")
        return ExtractedFile(path, output.name, output.size, output.sha256)
