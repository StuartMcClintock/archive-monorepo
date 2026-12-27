"""Files exchanged between the collector and the offline processor.

    staging/jobs/<job-id>.json       written by the collector, read-only to the processor
    staging/results/<job-id>/        written by the processor, read-only to the collector
    staging/results/heartbeat.json   processor liveness and self-reported isolation
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from police_archive.models import ExtractionStatus, FileFormat, Strict

JobId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
OutputName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,60}\.(txt|csv)$")]

MAX_OUTPUTS = 60
MAX_OUTPUT_BYTES = 200_000_000
MAX_RESULT_JSON = 65_536
RESULT_FILE = "result.json"
HEARTBEAT_FILE = "heartbeat.json"

# The worker died or was killed, so its structural checks may not have finished.
CRASHED = "worker_crashed"


class ProcessorJob(Strict):
    job_id: JobId
    format: FileFormat
    sha256: Sha256
    size: int = Field(ge=1)
    input_path: str = Field(max_length=400)  # Relative to the quarantine root.
    preview: bool = False  # Only the start of the document, with text recognition if needed.


class ProcessorOutput(Strict):
    name: OutputName
    size: int = Field(ge=0, le=MAX_OUTPUT_BYTES)
    sha256: Sha256


class ProcessorResult(Strict):
    job_id: JobId
    input_sha256: Sha256
    status: ExtractionStatus
    detail: str | None = Field(None, max_length=500)
    outputs: list[ProcessorOutput] = Field(default_factory=list, max_length=MAX_OUTPUTS)
