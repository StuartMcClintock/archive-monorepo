"""Filesystem-first archive for one department.

Layout below the archive root:

    US/<state>/<department-id>/{department,sources,coverage}.json
    US/<state>/<department-id>/<year|range|unknown-coverage>/{originals,extracted}/...
    US/<state>/<department-id>/<year|range|unknown-coverage>/manifest.jsonl

Write order is files, then manifest, then sources and index. A crash leaves at worst an
unreferenced file, which the next run overwrites with identical bytes.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from police_archive.config import Department
from police_archive.models import (
    Category,
    CategoryCoverage,
    Certainty,
    Classification,
    CollectionPage,
    DateSpan,
    DepartmentSources,
    DerivedFile,
    DocumentState,
    ExtractionStatus,
    FileFormat,
    ManifestEntry,
    PendingDomain,
    ScanRecord,
)
from police_archive.network.url_policy import host_of
from police_archive.processing.client import ExtractedFile
from police_archive.storage.index import ArchiveIndex
from police_archive.util import atomic_write_json, atomic_write_text, copy_verified, iso

COUNTRY = "US"
UNKNOWN_COVERAGE = "unknown-coverage"
LONG_SILENCE_DAYS = 92  # Most councils and newsletters appear at least every three months.


@dataclass
class NewVersion:
    """Everything known about an accepted file at the moment it is released."""

    source: Path
    sha256: str
    size: int
    format: FileFormat
    source_url: str
    final_url: str
    classification: Classification
    scan: ScanRecord
    extraction_status: ExtractionStatus
    run_id: str
    redirect_chain: list[str] = field(default_factory=list)
    discovered_on: str | None = None
    link_label: str | None = None
    source_filename: str | None = None
    publication_date: date | None = None
    coverage: DateSpan | None = None
    date_evidence: str | None = None
    coverage_certainty: Certainty | None = None
    coverage_guess: DateSpan | None = None
    coverage_clues: list[str] = field(default_factory=list)
    link_context: list[str] = field(default_factory=list)
    found_through: list[str] = field(default_factory=list)
    content_type: str | None = None
    extraction_detail: str | None = None
    extracted: list[ExtractedFile] = field(default_factory=list)
    etag: str | None = None
    last_modified: str | None = None


def coverage_label(coverage: DateSpan | None) -> str:
    if coverage is None:
        return UNKNOWN_COVERAGE
    first, last = coverage.start.year, coverage.end.year
    return str(first) if first == last else f"{first}-{last}"


def document_id(department_id: str, source_url: str) -> str:
    return hashlib.sha256(f"{department_id}\n{source_url}".encode()).hexdigest()[:16]


def _basename(version: NewVersion, identity: str, number: int) -> str:
    """Built only from controlled values; the source filename is metadata, never a path."""
    if version.coverage is None:
        period = "undated"
    elif version.coverage.start == version.coverage.end:
        period = version.coverage.start.isoformat()
    else:
        period = f"{version.coverage.start.isoformat()}_to_{version.coverage.end.isoformat()}"
    kind = version.classification.value.replace("_", "-")
    return f"{period}_{kind}_{identity}_v{number:03d}"


def merge_spans(spans: list[DateSpan]) -> list[DateSpan]:
    merged: list[DateSpan] = []
    for span in sorted(spans, key=lambda item: (item.start, item.end)):
        if merged and span.start <= merged[-1].end + timedelta(days=1):
            end = max(merged[-1].end, span.end)
            merged[-1] = DateSpan(start=merged[-1].start, end=end)
        else:
            merged.append(span)
    return merged


def uncovered_between(merged: list[DateSpan]) -> list[DateSpan]:
    return [
        DateSpan(start=a.end + timedelta(days=1), end=b.start - timedelta(days=1))
        for a, b in zip(merged, merged[1:], strict=False)
    ]


class DepartmentArchive:
    def __init__(self, root: Path, department: Department, index: ArchiveIndex) -> None:
        self.root = root
        self.department = department
        self._index = index
        self.relative = f"{COUNTRY}/{department.state}/{department.id}"
        self.directory = root / self.relative
        self.directory.mkdir(parents=True, exist_ok=True)
        self.entries: list[ManifestEntry] = self._load_manifests()
        self.sources = self._load_sources()
        self._index.add_versions(self.entries)  # Repairs the index after an interrupted run.

    def _load_manifests(self) -> list[ManifestEntry]:
        entries: list[ManifestEntry] = []
        for path in sorted(self.directory.glob("*/manifest.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    entries.append(ManifestEntry.model_validate_json(line))
        entries.sort(key=lambda entry: (entry.collected_at, entry.document_id, entry.version))
        return entries

    def _load_sources(self) -> DepartmentSources:
        path = self.directory / "sources.json"
        if path.exists():
            sources = DepartmentSources.model_validate_json(path.read_text(encoding="utf-8"))
        else:
            sources = DepartmentSources(department_id=self.department.id)
        for entry in self.entries:
            known = sources.documents.get(entry.source_url)
            if known is None or known.last_checked_at < entry.collected_at:
                sources.documents[entry.source_url] = self._state_from(entry, known)
        return sources

    @staticmethod
    def _state_from(entry: ManifestEntry, known: DocumentState | None) -> DocumentState:
        return DocumentState(
            document_id=entry.document_id,
            source_url=entry.source_url,
            label=entry.link_label,
            classification=entry.classification,
            current_sha256=entry.sha256,
            current_version_id=entry.version_id,
            etag=entry.http_etag,
            last_modified=entry.http_last_modified,
            first_collected_at=known.first_collected_at if known else entry.collected_at,
            last_checked_at=entry.collected_at,
        )

    def find_content(self, sha256: str) -> ManifestEntry | None:
        return next((entry for entry in self.entries if entry.sha256 == sha256), None)

    def versions_of(self, source_url: str) -> list[ManifestEntry]:
        return [entry for entry in self.entries if entry.source_url == source_url]

    def record_unchanged(
        self,
        source_url: str,
        label: str | None,
        entry: ManifestEntry,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> None:
        """Note a fresh check of a URL, including a second URL serving identical bytes."""
        known = self.sources.documents.get(source_url)
        now = iso()
        self.sources.documents[source_url] = DocumentState(
            document_id=document_id(self.department.id, source_url),
            source_url=source_url,
            label=label or (known.label if known else None),
            classification=entry.classification,
            current_sha256=entry.sha256,
            current_version_id=entry.version_id,
            etag=etag or (known.etag if known else None),
            last_modified=last_modified or (known.last_modified if known else None),
            first_collected_at=known.first_collected_at if known else now,
            last_checked_at=now,
        )
        self.save_sources()

    def commit(self, version: NewVersion) -> ManifestEntry:
        """Release an accepted file from quarantine into the archive."""
        identity = document_id(self.department.id, version.source_url)
        previous = max(
            self.versions_of(version.source_url), key=lambda entry: entry.version, default=None
        )
        number = previous.version + 1 if previous else 1
        base = _basename(version, identity, number)
        folder = f"{self.relative}/{coverage_label(version.coverage)}"
        original_path = f"{folder}/originals/{base}.{version.format.value}"
        copy_verified(version.source, self.root / original_path, version.sha256)
        derived = []
        for item in version.extracted:
            path = f"{folder}/extracted/{base}.{item.name}"
            copy_verified(item.path, self.root / path, item.sha256)
            derived.append(DerivedFile(path=path, size=item.size, sha256=item.sha256))

        entry = ManifestEntry(
            department_id=self.department.id,
            publishing_agency=self.department.name,
            source_url=version.source_url,
            final_url=version.final_url,
            redirect_chain=version.redirect_chain,
            discovered_on=version.discovered_on,
            link_label=version.link_label,
            source_filename=version.source_filename,
            classification=version.classification,
            publication_date=version.publication_date,
            coverage=version.coverage,
            date_evidence=version.date_evidence,
            coverage_certainty=version.coverage_certainty,
            coverage_guess=version.coverage_guess,
            coverage_clues=version.coverage_clues,
            link_context=version.link_context,
            found_through=version.found_through,
            source_time_zone=self.department.time_zone,
            collected_at=iso(),
            run_id=version.run_id,
            format=version.format,
            content_type=version.content_type,
            size=version.size,
            sha256=version.sha256,
            document_id=identity,
            version=number,
            version_id=f"{identity}-v{number:03d}-{version.sha256[:12]}",
            previous_version_id=previous.version_id if previous else None,
            original_path=original_path,
            extracted=derived,
            scan=version.scan,
            extraction_status=version.extraction_status,
            extraction_detail=version.extraction_detail,
            http_etag=version.etag,
            http_last_modified=version.last_modified,
        )
        manifest = self.root / folder / "manifest.jsonl"
        existing = manifest.read_text(encoding="utf-8") if manifest.exists() else ""
        atomic_write_text(manifest, existing + entry.model_dump_json() + "\n")
        self.entries.append(entry)
        known = self.sources.documents.get(version.source_url)
        self.sources.documents[version.source_url] = self._state_from(entry, known)
        self.save_sources()
        self._index.add_versions([entry])
        return entry

    def update_entry(self, entry: ManifestEntry) -> None:
        """Correct what is known about a preserved file. The file keeps its place and name, which
        handoffs refer to, so its folder can still say "unknown-coverage"."""
        manifest = self.root / Path(entry.original_path).parent.parent / "manifest.jsonl"
        lines = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if line.strip():
                known = ManifestEntry.model_validate_json(line)
                lines.append(entry.model_dump_json() if known.version_id == entry.version_id
                             else line)
        atomic_write_text(manifest, "\n".join(lines) + "\n")
        self.entries = [
            entry if known.version_id == entry.version_id else known for known in self.entries
        ]
        self._index.add_versions([entry])

    def register_page(self, url: str, label: str | None) -> None:
        if all(page.url != url for page in self.sources.collection_pages):
            self.sources.collection_pages.append(
                CollectionPage(url=url, label=label, registered_at=iso())
            )
            self.save_sources()

    def record_pending_domain(self, url: str, found_on: str | None, reason: str) -> PendingDomain:
        """Record a candidate for a person to review. This never changes the allowlist."""
        host, now = host_of(url), iso()
        known = self.sources.pending_domains.get(host)
        pending = PendingDomain(
            host=host,
            example_url=known.example_url if known else url,
            found_on=known.found_on if known else found_on,
            reason=known.reason if known else reason,
            first_seen=known.first_seen if known else now,
            last_seen=now,
        )
        self.sources.pending_domains[host] = pending
        self.save_sources()
        return pending

    def record_linked_host(self, url: str, found_on: str) -> None:
        """A host that a rule of the operator opens, because this page links to it. It is kept with
        those that wait for a person. Only the rule tells them apart, so without it, it waits."""
        known, now = self.sources.pending_domains.get(host_of(url)), iso()
        self.sources.pending_domains[host_of(url)] = PendingDomain(
            host=host_of(url), example_url=url, found_on=found_on,
            reason="linked_from_the_official_website",
            first_seen=known.first_seen if known else now, last_seen=now,
        )
        self.save_sources()

    def save_sources(self) -> None:
        atomic_write_json(
            self.directory / "sources.json", self.sources.model_dump(mode="json")
        )

    def periods_of(self, category: Category) -> list[DateSpan]:
        return merge_spans([
            entry.coverage
            for entry in self.entries
            if entry.coverage and entry.classification.category is category
        ])

    def observed_periods(self) -> list[DateSpan]:
        """Of the call records. Mixed with minutes and news, gaps in the logs would be hidden."""
        return self.periods_of(Category.CALLS)

    def coverage_by_category(self) -> dict[str, CategoryCoverage]:
        """Only the categories that the archive has something of."""
        found = {}
        for category in Category:
            entries = [e for e in self.entries if e.classification.category is category]
            spans = [entry.coverage for entry in entries if entry.coverage]
            if entries:
                found[category.value] = CategoryCoverage(
                    files=len(entries),
                    undated=len(entries) - len(spans),
                    first=min((span.start for span in spans), default=None),
                    last=max((span.end for span in spans), default=None),
                )
        return found

    def long_silences(self) -> list[tuple[Category, DateSpan]]:
        """Months without minutes or a newsletter. Other categories have no regular rhythm."""
        return [
            (category, span)
            for category in (Category.MEETINGS, Category.NEWSLETTERS)
            for span in uncovered_between(self.periods_of(category))
            if (span.end - span.start).days >= LONG_SILENCE_DAYS
        ]

    def write_metadata(self) -> None:
        department = self.department
        atomic_write_json(
            self.directory / "department.json",
            {
                "schema_version": 1,
                "id": department.id,
                "name": department.name,
                "city": department.city,
                "state": department.state,
                "country": COUNTRY,
                "agency_type": department.agency_type,
                "time_zone": department.time_zone,
                "seed_urls": department.seed_urls,
                "dataset_urls": department.dataset_urls,
                "approved_hosts": department.approved_hosts,
                "third_party_hosts": [
                    entry.model_dump(mode="json") for entry in department.third_party_hosts
                ],
            },
        )
        periods = self.observed_periods()
        atomic_write_json(
            self.directory / "coverage.json",
            {
                "schema_version": 1,
                "department_id": department.id,
                "status": "partial" if any(e.coverage for e in self.entries) else "unknown",
                "observed_periods": [span.model_dump(mode="json") for span in periods],
                "uncovered_intervals": [
                    span.model_dump(mode="json") for span in uncovered_between(periods)
                ],
                "by_category": {
                    name: item.model_dump(mode="json")
                    for name, item in self.coverage_by_category().items()
                },
                "versions_with_unknown_coverage": sum(
                    entry.coverage is None for entry in self.entries
                ),
                "note": (
                    "observed_periods and uncovered_intervals are of the category calls. "
                    "Periods are confirmed or likely: see coverage_certainty in the manifests. "
                    "Uncertain guesses are not counted. Completeness "
                    "within or outside them has not been established. An uncovered interval may "
                    "mean unpublished, removed, unsupported or not found."
                ),
                "updated_at": iso(),
            },
        )
