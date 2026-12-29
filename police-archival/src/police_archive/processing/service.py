"""Offline processor loop. Runs in a container with no network and no credentials."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import ValidationError

from police_archive.models import ExtractionStatus, FileFormat
from police_archive.processing.protocol import (
    CRASHED,
    HEARTBEAT_FILE,
    MAX_RESULT_JSON,
    RESULT_FILE,
    ProcessorJob,
    ProcessorOutput,
    ProcessorResult,
)
from police_archive.processing.worker import STATUS_FILE
from police_archive.security.preflight import (
    SecurityConfigurationError,
    container_problems,
    forbidden_credentials,
)
from police_archive.util import (
    UnsafePathError,
    atomic_write_json,
    iso,
    read_regular,
    resolve_inside,
    sha256_file,
)

WORKER_TIMEOUT_SECONDS = 240
POLL_SECONDS = 1.0

Worker = Callable[[ProcessorJob, Path, Path, bool], None]


def run_worker(job: ProcessorJob, source: Path, output_dir: Path, recognize: bool) -> None:
    """Fixed argument vector, no shell, empty environment."""
    mode = ["preview"] if job.preview else [] if recognize else ["no-ocr"]
    subprocess.run(
        [
            sys.executable, "-I", "-m", "police_archive.processing.worker",
            job.format.value, str(source), str(output_dir), *mode,
        ],
        check=True,
        timeout=WORKER_TIMEOUT_SECONDS,
        env={"LANG": "C.UTF-8"},
        cwd=output_dir,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class ProcessorService:
    def __init__(
        self, quarantine_dir: Path, staging_dir: Path, worker: Worker = run_worker
    ) -> None:
        self._quarantine = quarantine_dir
        self._jobs = staging_dir / "jobs"
        self._results = staging_dir / "results"
        self._worker = worker

    def heartbeat(self) -> None:
        atomic_write_json(
            self._results / HEARTBEAT_FILE,
            {"at": iso(), "network_interfaces": external_interfaces()},
        )

    def process_pending(self) -> int:
        """Handle each waiting job once, then drop results whose job was withdrawn."""
        handled = 0
        known: set[str] = set()
        for path in sorted(self._jobs.glob("*.json")):
            try:
                job = ProcessorJob.model_validate_json(read_regular(path, MAX_RESULT_JSON))
            except (UnsafePathError, ValidationError):
                continue  # The collector times out and records a failure.
            known.add(job.job_id)
            if path.stem == job.job_id and not (self._results / job.job_id).exists():
                self._process(job)
                self.heartbeat()  # A queue of scans takes longer than a heartbeat may be old.
                handled += 1
        for entry in self._results.iterdir():
            if entry.is_dir() and not entry.is_symlink() and entry.name not in known:
                shutil.rmtree(entry, ignore_errors=True)
        return handled

    def _process(self, job: ProcessorJob) -> None:
        work = self._results / f".work-{job.job_id}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        result = self._run(job, work)
        keep = {output.name for output in result.outputs}
        for entry in work.iterdir():
            if entry.name not in keep:
                entry.unlink()
        atomic_write_json(work / RESULT_FILE, result.model_dump(mode="json"))
        os.replace(work, self._results / job.job_id)

    def _run(self, job: ProcessorJob, work: Path) -> ProcessorResult:
        def finish(
            status: ExtractionStatus,
            detail: str | None,
            outputs: list[ProcessorOutput] | None = None,
        ) -> ProcessorResult:
            return ProcessorResult(
                job_id=job.job_id,
                input_sha256=job.sha256,
                status=status,
                detail=detail[:500] if detail else None,
                outputs=outputs or [],
            )

        try:
            source = resolve_inside(self._quarantine, job.input_path)
            if sha256_file(source) != (job.sha256, job.size):
                return finish(ExtractionStatus.REJECTED, "input_checksum_mismatch")
            try:
                self._worker(job, source, work, True)
            except subprocess.SubprocessError:
                if job.preview or job.format is not FileFormat.PDF:
                    raise
                # Reading scanned pages takes the most time and memory, and is not worth a file.
                self._worker(job, source, work, False)
            reported = json.loads(read_regular(work / STATUS_FILE, MAX_RESULT_JSON))
            outputs = []
            for name in reported["outputs"]:
                digest, size = sha256_file(resolve_inside(work, name))
                outputs.append(ProcessorOutput(name=name, size=size, sha256=digest))
            return finish(ExtractionStatus(reported["status"]), reported["detail"], outputs)
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as exc:
            return finish(ExtractionStatus.REJECTED, f"{CRASHED}:{type(exc).__name__}")


def external_interfaces() -> list[str]:
    return sorted(name for _, name in socket.if_nameindex() if not name.startswith("lo"))


def main() -> None:
    problems = container_problems() + forbidden_credentials(os.environ)
    # Kernels may create inert tunnel devices in every namespace; a `none` network has no eth*.
    if any(name.startswith(("eth", "en", "wl")) for name in external_interfaces()):
        problems.append("the processor container has a network interface")
    if problems:
        sys.exit(f"processor refused to start: {SecurityConfigurationError(problems)}")
    service = ProcessorService(
        Path(os.environ.get("POLICE_ARCHIVE_QUARANTINE", "/data/quarantine")),
        Path(os.environ.get("POLICE_ARCHIVE_STAGING", "/data/staging")),
    )
    while True:
        service.heartbeat()
        service.process_pending()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
