"""Work out again which periods the archived files cover. No network, no model, no downloads.

For files from before periods were read from the documents, and for when the rules improve.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date

from police_archive.config import Configuration
from police_archive.documents.dates import verify_span
from police_archive.documents.period import (
    Labels,
    Period,
    clean_clues,
    read_period,
    read_text,
    text_files,
)
from police_archive.fetch.html import url_filename
from police_archive.models import Certainty, ManifestEntry
from police_archive.orchestration.runner import INDEX_NAME, run_lock
from police_archive.storage.archive import COUNTRY, DepartmentArchive
from police_archive.storage.index import ArchiveIndex
from police_archive.util import resolve_inside


@dataclass(frozen=True)
class Redone:
    entry: ManifestEntry
    period: Period


def redo_periods(configuration: Configuration, dry_run: bool = False) -> Iterator[Redone]:
    storage = configuration.settings.storage
    root = storage.archive_dir
    with run_lock(storage.staging_dir):  # Never while a collection writes the same manifests.
        index = ArchiveIndex(root / INDEX_NAME)
        try:
            for department in configuration.departments:
                if not (root / COUNTRY / department.state / department.id).is_dir():
                    continue
                archive = DepartmentArchive(root, department, index)
                for entry in list(archive.entries):
                    yield Redone(entry, _redo(archive, entry, dry_run))
                if archive.entries and not dry_run:
                    archive.write_metadata()
        finally:
            index.close()


def _redo(archive: DepartmentArchive, entry: ManifestEntry, dry_run: bool) -> Period:
    path = entry.found_through
    if not path and entry.discovered_on:
        # Older records hold only the address of the last page. Its name is known if the agent
        # registered it.
        path = [
            page.label
            for page in archive.sources.collection_pages
            if page.url == entry.discovered_on and page.label
        ]
    names = [
        entry.link_label, *entry.link_context, url_filename(entry.source_url), entry.source_filename
    ]
    latest = date.fromisoformat(entry.collected_at[:10])
    files = text_files(
        entry.extraction_status,
        resolve_inside(archive.root, entry.original_path),
        [resolve_inside(archive.root, item.path) for item in entry.extracted],
    )
    own = [name for name in names if name]
    known = entry.coverage
    chosen = verify_span(known.start, known.end, own) if known else None
    period = read_period(
        entry.classification.lists_entries,
        Labels(tuple(own), tuple(path)),
        read_text(files),
        latest,
        chosen[0] if chosen else None,
    )
    said = [clue for clue in entry.coverage_clues if clue.startswith("agent: ")]
    period = replace(period, clues=[*period.clues, *said])
    if period.certainty is Certainty.UNKNOWN and (known or entry.coverage_guess):
        # The rules find nothing, so what the agent or an earlier version said remains.
        level = Certainty.LIKELY if known else Certainty.UNCERTAIN
        return Period(
            entry.coverage_certainty or level, known or entry.coverage_guess, entry.coverage_clues
        )
    if not dry_run:
        archive.update_entry(
            entry.model_copy(
                update={
                    "coverage": period.coverage,
                    "coverage_certainty": period.certainty,
                    "coverage_guess": period.guess,
                    "coverage_clues": clean_clues(period),
                    "found_through": path,
                }
            )
        )
    return period
