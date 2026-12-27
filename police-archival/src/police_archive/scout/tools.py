"""The scout's complete tool surface. It has no way to archive or to name a URL."""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import BaseModel, Field

from police_archive.agent.tools import LinkId, ListLinks, PageId
from police_archive.models import Strict

# Deliberately no categories besides call logs. The scout names what it sees, and people classify
# the results of many departments afterwards.
DocumentKind = Literal["calls_for_service", "other"]
DOCUMENT_KINDS: tuple[str, ...] = get_args(DocumentKind)
Access = Literal["files", "table_on_page", "search_form", "login", "dashboard", "unknown"]
Updates = Literal["daily", "weekly", "monthly", "quarterly", "yearly", "irregular", "unknown"]
ArchiveGap = Literal["likely", "possible", "unlikely", "unknown"]
# Not "name": the CLI backends use that for the tool. Texts are cut later, not refused for length,
# because these backends cannot tell the model about a maximum.
SeriesName = Annotated[str, Field(
    min_length=3, max_length=2_000,
    description="A short, specific name for this series of records, close to the website's words.",
)]


# Not a LinkId: a bad example is ignored, and must not cost the whole finding.
ExampleLink = Annotated[str | None, Field(
    max_length=2_000, description="A link id such as L12, or nothing if there is none.")]


class OpenPage(Strict):
    """Open a link as a webpage. It becomes the current page."""

    link_id: LinkId


class ReadFile(Strict):
    """Read the start of a linked file, also of a scan. Nothing is saved."""

    link_id: LinkId


class SetPolicePage(Strict):
    """Name the opened page that is the main page of this police department or sheriff."""

    page_id: PageId


class RecordDocuments(Strict):
    """Record that an opened page publishes one series of records, with up to three example links.

    Calling it again for the same series adds to it.
    """

    page_id: PageId
    kind: DocumentKind
    series_name: SeriesName
    # Expected, but a finding without them is worth more than none. The answer asks for them.
    description: Annotated[str | None, Field(
        max_length=5_000,
        description="Always give this: what the records are and contain, as far as seen.")] = None
    historical_interest: Annotated[str | None, Field(
        max_length=5_000,
        description="Always give this: what a historian could learn about the community, and "
                    "about the department.")] = None
    archive_gap: Annotated[ArchiveGap, Field(
        description="Always give this: how likely it is that general web archives do not have "
                    "these records.")] = "unknown"
    archive_gap_reason: Annotated[str | None, Field(
        max_length=5_000, description="What about the website suggests that.")] = None
    example_link: ExampleLink = None
    oldest_link: ExampleLink = None
    newest_link: ExampleLink = None
    notes: Annotated[str | None, Field(
        max_length=5_000,
        description="Anything else worth keeping that fits nowhere else, such as gaps, changes "
                    "of format, or why there is no example.")] = None
    access: Annotated[Access, Field(description="How the records are offered.")] = "unknown"
    updates: Annotated[Updates, Field(description="How often new ones appear.")] = "unknown"
    keeps_only_recent: Annotated[
        bool, Field(description="True if old entries are removed from the website.")
    ] = False


class NoteOutsideHost(Strict):
    """Ask a person to review an unapproved outside website that seems to hold the records."""

    link_id: LinkId
    kind: DocumentKind
    series_name: SeriesName


class Finish(Strict):
    """End the survey when the likely places are covered."""

    summary: str = Field(max_length=5_000)


TOOLS: dict[str, type[BaseModel]] = {
    "open_page": OpenPage,
    "read_file": ReadFile,
    "list_links": ListLinks,
    "set_police_page": SetPolicePage,
    "record_documents": RecordDocuments,
    "note_outside_host": NoteOutsideHost,
    "finish": Finish,
}
