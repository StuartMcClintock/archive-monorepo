"""Reads the start of one file and forgets it: the collector's checks, without the archive."""

from __future__ import annotations

import re
from dataclasses import dataclass

from police_archive.config import Limits
from police_archive.documents.period import read_text, text_files
from police_archive.documents.scanner import ScannerError
from police_archive.documents.signature import SignatureRejected
from police_archive.fetch.html import mask_sensitive
from police_archive.fetch.page import HTML_TYPES
from police_archive.fetch.retry import with_retries
from police_archive.models import FileFormat
from police_archive.orchestration.download import Download, download
from police_archive.orchestration.job import Dependencies
from police_archive.processing.client import ProcessorError
from police_archive.scout.models import FileReading
from police_archive.storage.quarantine import ByteBudget, Quarantine
from police_archive.util import clean_metadata

EXCERPT_CHARS = 3_000
WEBPAGE = "is_a_webpage"


@dataclass(frozen=True)
class FileReader:
    dependencies: Dependencies
    quarantine: Quarantine
    limits: Limits
    run_id: str
    department_id: str

    async def read(self, url: str) -> tuple[FileReading, str]:
        """What was found, and the start of the text for the model. Raises FetchError."""
        budget = ByteBudget(self.limits.max_download_bytes)
        found = await with_retries(
            lambda: download(
                self.dependencies.fetcher, self.quarantine, budget, self.limits, self.run_id,
                self.department_id, url,
            ),
            self.limits, self.dependencies.sleep,
        )
        try:
            return await self._examine(found, url)
        finally:
            found.path.unlink(missing_ok=True)

    async def _examine(self, found: Download, url: str) -> tuple[FileReading, str]:
        reading = FileReading(read=False, size=found.size)
        try:
            file_format = found.identify(url)
        except SignatureRejected as exc:
            declared = (found.fetched.content_type or "").split(";", 1)[0].strip().lower()
            reading.problem = WEBPAGE if declared in HTML_TYPES else exc.reason
            return reading, ""
        reading.format = file_format.value
        if file_format is FileFormat.HTML:
            reading.problem = WEBPAGE
            return reading, ""
        try:
            scan = await self.dependencies.scanner.scan(found.path)
            if scan.status != "clean":
                reading.problem = "malware_detected"
                return reading, ""
            async with self.dependencies.extractor.process(
                found.path, file_format, found.sha256, found.size, preview=True
            ) as result:
                paths = text_files(result.status, found.path, [item.path for item in result.files])
                text = tidy(read_text(paths[:3]))
        except ScannerError:
            reading.problem = "scanner_error"
            return reading, ""
        except ProcessorError:
            reading.problem = "processor_error"
            return reading, ""
        reading.detail = clean_metadata(result.detail)
        reading.read = bool(text)
        if not text:
            reading.problem = result.status.value
        reading.by_ocr = reading.read and "ocr_confidence" in (result.detail or "")
        return reading, text


def tidy(text: str) -> str:
    """Lines stay, because they show how a log is built. Masked before it is cut."""
    lines = (clean_metadata(line, 500) for line in text[: 10 * EXCERPT_CHARS].splitlines())
    joined = "\n".join(line for line in lines if line)
    return re.sub(r"(\S)\1{9,}", r"\1\1\1", mask_sensitive(joined))[:EXCERPT_CHARS]
