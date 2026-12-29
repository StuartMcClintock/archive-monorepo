"""Download, validate, scan, extract and archive one resource, failing closed at each step."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from police_archive.config import Department, Limits
from police_archive.documents.period import (
    Labels,
    Period,
    clean_clues,
    read_period,
    read_text,
    text_files,
)
from police_archive.documents.scanner import Scanner, ScannerError
from police_archive.documents.signature import SignatureRejected
from police_archive.eventlog import EventLog
from police_archive.fetch.client import Fetched, FetchError, Fetcher
from police_archive.fetch.html import url_filename
from police_archive.fetch.retry import Sleep, with_retries
from police_archive.models import (
    Classification,
    DateSpan,
    ExtractionStatus,
    FileFormat,
    ManifestEntry,
    OutcomeStatus,
    ResourceOutcome,
)
from police_archive.orchestration.download import Download, download
from police_archive.processing.client import Extractor, ProcessorError
from police_archive.storage.archive import DepartmentArchive, NewVersion
from police_archive.storage.quarantine import ByteBudget, Quarantine, StorageLimitError
from police_archive.util import clean_metadata

_DENIED_STATUS = frozenset({401, 403, 407, 451})
_MISSING_STATUS = frozenset({404, 410})
TOO_LARGE = "response_too_large"
_UNAPPROVED = frozenset({"host_not_approved", "redirect_not_approved"})


@dataclass
class AcquireRequest:
    url: str
    classification: Classification
    label: str | None = None
    discovered_on: str | None = None
    coverage: DateSpan | None = None  # Only a period that the link's own words state.
    suggestion: DateSpan | None = None
    basis: str | None = None
    link_context: list[str] = field(default_factory=list)
    found_through: list[str] = field(default_factory=list)
    publication_date: date | None = None
    date_evidence: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    large: bool = False  # At the end of a department, up to max_large_file_bytes.
    unopened: bool = False  # Nobody has looked at this link, so a web page is not yet a record.
    # Decides from the content whether an unopened web page is a record after all.
    is_one_record: Callable[[Fetched, bytes], bool] | None = None


def _period(request: AcquireRequest, filename: str | None, texts: list[Path]) -> Period:
    latest = datetime.now(UTC).date()
    names = [request.label, *request.link_context, url_filename(request.url), filename]
    return read_period(
        request.classification,
        Labels(tuple(name for name in names if name), tuple(request.found_through)),
        read_text(texts),
        latest,
        request.coverage,
        request.suggestion,
        request.basis,
    )


class UnopenedPage(Exception):
    """The link led to a web page instead of a file. Nothing was archived."""

    def __init__(self, fetched: Fetched, data: bytes) -> None:
        super().__init__(fetched.final_url)
        self.fetched = fetched
        self.data = data


@dataclass
class Acquirer:
    department: Department
    limits: Limits
    run_id: str
    fetcher: Fetcher
    scanner: Scanner
    extractor: Extractor
    archive: DepartmentArchive
    quarantine: Quarantine
    budget: ByteBudget
    log: EventLog
    sleep: Sleep = asyncio.sleep
    outcomes: dict[str, ResourceOutcome] = field(default_factory=dict)

    async def acquire(self, request: AcquireRequest) -> ResourceOutcome:
        try:
            download = await with_retries(lambda: self._download(request), self.limits, self.sleep)
        except FetchError as exc:
            return self.record_fetch_failure(
                request.url, exc, request.label, request.classification, request.discovered_on
            )
        except StorageLimitError:
            return self._record(request, OutcomeStatus.FAILED, code="storage_limit")

        if download.fetched.not_modified:
            entry = self._current_entry(request.url)
            if entry is None:
                return self._record(request, OutcomeStatus.FAILED, code="unexpected_not_modified")
            self.archive.record_unchanged(request.url, request.label, entry)
            return self._record(
                request, OutcomeStatus.UNCHANGED, code="not_modified", version_id=entry.version_id
            )
        return await self._release(request, download)

    async def _download(self, request: AcquireRequest) -> Download:
        limits = self.limits.for_large_files() if request.large else self.limits
        return await download(
            self.fetcher, self.quarantine, self.budget, limits, self.run_id,
            self.department.id, request.url, request.etag, request.last_modified,
        )

    async def _release(self, request: AcquireRequest, download: Download) -> ResourceOutcome:
        fetched = download.fetched
        same = self.archive.find_content(download.sha256)
        if same is not None:
            self._discard(download)
            repeated = request.url in self.archive.sources.documents
            self.archive.record_unchanged(
                request.url, request.label, same, fetched.etag, fetched.last_modified
            )
            return self._record(
                request,
                OutcomeStatus.UNCHANGED,
                code="same_content" if repeated else "identical_to_archived_file",
                version_id=same.version_id,
            )

        filename = download.sent_filename
        try:
            file_format = download.identify(request.url)
        except SignatureRejected as exc:
            if exc.reason == "empty_file":
                self._discard(download)
                return self._record(request, OutcomeStatus.FAILED, code=exc.reason)
            return self._quarantine(request, download, exc.reason, exc.detail)
        if (
            request.unopened
            and file_format is FileFormat.HTML
            and download.size <= self.limits.max_page_bytes
        ):
            data = download.path.read_bytes()
            if request.is_one_record is None or not request.is_one_record(fetched, data):
                self._discard(download)
                raise UnopenedPage(fetched, data)
        try:
            scan = await self.scanner.scan(download.path)
        except ScannerError as exc:
            return self._quarantine(request, download, "scanner_error", str(exc))
        if scan.status != "clean":
            return self._quarantine(request, download, "malware_detected", scan.signature)

        try:
            async with self.extractor.process(
                download.path, file_format, download.sha256, download.size
            ) as extraction:
                if extraction.status is ExtractionStatus.REJECTED:
                    return self._quarantine(
                        request, download, "processor_rejected", extraction.detail
                    )
                source_filename = clean_metadata(filename or url_filename(fetched.final_url))
                period = await asyncio.to_thread(
                    _period,
                    request,
                    source_filename,
                    text_files(
                        extraction.status, download.path, [item.path for item in extraction.files]
                    ),
                )
                version = NewVersion(
                    source=download.path,
                    sha256=download.sha256,
                    size=download.size,
                    format=file_format,
                    source_url=request.url,
                    final_url=fetched.final_url,
                    redirect_chain=fetched.redirects,
                    discovered_on=request.discovered_on,
                    link_label=clean_metadata(request.label),
                    source_filename=source_filename,
                    classification=request.classification,
                    publication_date=request.publication_date,
                    coverage=period.coverage,
                    coverage_certainty=period.certainty,
                    coverage_guess=period.guess,
                    coverage_clues=clean_clues(period),
                    date_evidence=clean_metadata(request.date_evidence),
                    link_context=request.link_context,
                    found_through=request.found_through,
                    content_type=clean_metadata(fetched.content_type, 100),
                    scan=scan,
                    extraction_status=extraction.status,
                    extraction_detail=clean_metadata(extraction.detail),
                    extracted=extraction.files,
                    run_id=self.run_id,
                    etag=fetched.etag,
                    last_modified=fetched.last_modified,
                )
                self.budget.take(sum(item.size for item in extraction.files))
                # Another task must not run between the duplicate check and the manifest write,
                # and one department is only ever handled by one job, so this stays synchronous.
                entry = self.archive.commit(version)
        except ProcessorError as exc:
            return self._quarantine(request, download, "processor_error", str(exc))
        except StorageLimitError:
            self._discard(download)
            return self._record(request, OutcomeStatus.FAILED, code="storage_limit")
        download.path.unlink(missing_ok=True)  # The archive copy now owns these bytes.
        self.log.write(
            "archived",
            url=request.url,
            sha256=entry.sha256,
            bytes=entry.size,
            version_id=entry.version_id,
        )
        return self._record(
            request,
            OutcomeStatus.COLLECTED,
            code="new_version" if entry.version > 1 else "new_document",
            version_id=entry.version_id,
            original_path=entry.original_path,
        )

    def _current_entry(self, url: str) -> ManifestEntry | None:
        state = self.archive.sources.documents.get(url)
        return self.archive.find_content(state.current_sha256) if state else None

    def _discard(self, download: Download) -> None:
        download.path.unlink(missing_ok=True)
        self.budget.give_back(download.size)

    def _quarantine(
        self, request: AcquireRequest, download: Download, code: str, detail: str | None
    ) -> ResourceOutcome:
        detail = clean_metadata(detail)
        self.quarantine.reject(
            download.path,
            self.department.id,
            download.sha256,
            {
                "department_id": self.department.id,
                "run_id": self.run_id,
                "source_url": request.url,
                "size": download.size,
                "declared_content_type": clean_metadata(download.fetched.content_type, 100),
                "reason": code,
                "detail": detail,
            },
        )
        return self._record(request, OutcomeStatus.QUARANTINED, code=code, detail=detail)

    def record_fetch_failure(
        self,
        url: str,
        error: FetchError,
        label: str | None = None,
        classification: Classification | None = None,
        discovered_on: str | None = None,
    ) -> ResourceOutcome:
        """Keep denial, absence, unsupported transfer and plain failure distinct."""
        if error.code in _UNAPPROVED and error.url:
            self.archive.record_pending_domain(error.url, discovered_on or url, error.code)
            status = OutcomeStatus.PENDING_DOMAIN_APPROVAL
        elif error.code == "robots_disallowed" or error.upstream_status in _DENIED_STATUS:
            status = OutcomeStatus.ACCESS_DENIED
        elif error.upstream_status in _MISSING_STATUS:
            status = OutcomeStatus.UNAVAILABLE
        elif error.code == "content_encoding":
            status = OutcomeStatus.UNSUPPORTED
        else:
            status = OutcomeStatus.FAILED
        code = f"http_{error.upstream_status}" if error.upstream_status else error.code
        return self.add_outcome(
            ResourceOutcome(
                status=status,
                source_url=url,
                label=clean_metadata(label),
                classification=classification,
                code=code,
                detail=clean_metadata(error.detail),
            )
        )

    def _record(
        self,
        request: AcquireRequest,
        status: OutcomeStatus,
        *,
        code: str,
        detail: str | None = None,
        version_id: str | None = None,
        original_path: str | None = None,
    ) -> ResourceOutcome:
        return self.add_outcome(
            ResourceOutcome(
                status=status,
                source_url=request.url,
                label=clean_metadata(request.label),
                classification=request.classification,
                code=code,
                detail=detail,
                version_id=version_id,
                original_path=original_path,
            )
        )

    def add_outcome(self, outcome: ResourceOutcome) -> ResourceOutcome:
        self.outcomes[outcome.source_url] = outcome
        self.log.write(
            "resource", url=outcome.source_url, status=outcome.status.value, code=outcome.code
        )
        return outcome
