"""Domain models shared by the agent, storage and reporting layers."""

from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Classification(StrEnum):
    CALLS_FOR_SERVICE_LOG = "calls_for_service_log"
    DISPATCH_LOG = "dispatch_log"
    CAD_RECORDS = "cad_records"
    CALLS_FOR_SERVICE_DATASET = "calls_for_service_dataset"
    COMBINED_INCIDENT_CALL_LOG = "combined_incident_call_log"


class FileFormat(StrEnum):
    PDF = "pdf"
    CSV = "csv"
    JSON = "json"
    TEXT = "txt"
    HTML = "html"
    XLSX = "xlsx"


class OutcomeStatus(StrEnum):
    """What happened to one relevant resource during one run."""

    COLLECTED = "collected"
    UNCHANGED = "unchanged"
    QUARANTINED = "quarantined"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"
    ACCESS_DENIED = "access_denied"
    UNAVAILABLE = "unavailable"
    PENDING_DOMAIN_APPROVAL = "pending_domain_approval"


class JobStatus(StrEnum):
    COMPLETED = "completed"  # The agent finished; every known relevant item was handled.
    COMPLETED_WITH_GAPS = "completed_with_gaps"  # Finalized safely; coverage is partial.
    FAILED = "failed"  # The operation itself failed or timed out. Never handed off.


class ExtractionStatus(StrEnum):
    EXTRACTED = "extracted"
    NATIVE = "native_machine_readable"  # CSV/JSON/text: the original is the readable form.
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    REJECTED = "rejected"  # Structural safety rejection: quarantine, never archive.


class DateSpan(Strict):
    start: date
    end: date


class Certainty(StrEnum):
    """How sure a period is, decided by the rules in documents/period.py."""

    CONFIRMED = "confirmed"  # A full period is stated, and the dates of the entries agree.
    LIKELY = "likely"  # Pieced together, or stated or observed only.
    UNCERTAIN = "uncertain"  # Weak or contradictory clues. A guess, never counted as coverage.
    UNKNOWN = "unknown"


class ScanRecord(Strict):
    status: str  # clean | infected | error
    engine: str | None = None
    signature: str | None = None
    scanned_at: str
    note: str = "A clean scan is not a guarantee that the file is safe."


class DerivedFile(Strict):
    path: str
    size: int
    sha256: str


class ManifestEntry(Strict):
    """One preserved version of one resource. Paths are relative to the archive root."""

    schema_version: int = 1
    department_id: str
    publishing_agency: str
    source_url: str
    final_url: str
    redirect_chain: list[str] = Field(default_factory=list)
    discovered_on: str | None = None
    link_label: str | None = None
    source_filename: str | None = None
    classification: Classification
    publication_date: date | None = None
    coverage: DateSpan | None = None
    date_evidence: str | None = None
    # Absent in records from before periods were worked out from the path and the text.
    coverage_certainty: Certainty | None = None
    coverage_guess: DateSpan | None = None  # Set only when uncertain.
    coverage_clues: list[str] = Field(default_factory=list)
    link_context: list[str] = Field(default_factory=list)  # Table row and heading of the link.
    found_through: list[str] = Field(default_factory=list)  # Pages opened, the nearest first.
    source_time_zone: str | None = None
    collected_at: str
    run_id: str
    format: FileFormat
    content_type: str | None = None
    size: int
    sha256: str
    document_id: str
    version: int
    version_id: str
    previous_version_id: str | None = None
    original_path: str
    extracted: list[DerivedFile] = Field(default_factory=list)
    scan: ScanRecord
    extraction_status: ExtractionStatus
    extraction_detail: str | None = None
    http_etag: str | None = None
    http_last_modified: str | None = None


class ResourceOutcome(Strict):
    """Per-resource result, recorded even when nothing was archived."""

    status: OutcomeStatus
    source_url: str
    label: str | None = None
    classification: Classification | None = None
    version_id: str | None = None
    original_path: str | None = None
    code: str | None = None
    detail: str | None = None


class PendingDomain(Strict):
    host: str
    example_url: str
    found_on: str | None = None
    reason: str
    first_seen: str
    last_seen: str


class DocumentState(Strict):
    """Latest known state of a source URL, used for incremental collection."""

    document_id: str
    source_url: str
    label: str | None = None
    classification: Classification
    current_sha256: str
    current_version_id: str
    etag: str | None = None
    last_modified: str | None = None
    first_collected_at: str
    last_checked_at: str


class CollectionPage(Strict):
    url: str
    label: str | None = None
    registered_at: str


class DepartmentSources(Strict):
    schema_version: int = 1
    department_id: str
    collection_pages: list[CollectionPage] = Field(default_factory=list)
    documents: dict[str, DocumentState] = Field(default_factory=dict)
    pending_domains: dict[str, PendingDomain] = Field(default_factory=dict)


class DepartmentResult(Strict):
    schema_version: int = 1
    run_id: str
    department_id: str
    mode: str
    status: JobStatus
    started_at: str
    finished_at: str
    stop_reason: str
    error: str | None = None
    counts: dict[str, int]
    observed_periods: list[DateSpan] = Field(default_factory=list)
    coverage_status: str = "unknown"  # unknown | partial. "Complete" is never asserted.
    known_gaps: list[str] = Field(default_factory=list)
    resources: list[ResourceOutcome] = Field(default_factory=list)
    pending_domains: list[PendingDomain] = Field(default_factory=list)
    usage: dict[str, int | None] = Field(default_factory=dict)
