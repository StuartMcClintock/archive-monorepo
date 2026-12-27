"""The scout's complete tool surface. It has no way to download, to archive or to name a URL."""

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
SeriesName = Annotated[str, Field(
    min_length=3, max_length=200,
    description="A short, specific name for this series of records, close to the website's words.",
)]


class OpenPage(Strict):
    """Open a link as a webpage. It becomes the current page."""

    link_id: LinkId


class SetPolicePage(Strict):
    """Name the opened page that is the main page of this police department or sheriff."""

    page_id: PageId


class RecordDocuments(Strict):
    """Record that an opened page publishes one series of records, with a typical link from it."""

    page_id: PageId
    kind: DocumentKind
    name: SeriesName
    description: Annotated[str, Field(
        max_length=600, description="What the records are and what they contain, as far as seen.")]
    historical_interest: Annotated[str, Field(
        max_length=600,
        description="What a historian could learn about the community, and about the department.",
    )]
    archive_gap: Annotated[ArchiveGap, Field(
        description="How likely it is that general web archives do not have these records.")]
    archive_gap_reason: Annotated[str, Field(
        max_length=600, description="What about the website suggests that.")]
    example_link: Annotated[LinkId | None, Field(description="A typical link on that page.")] = None
    access: Annotated[Access, Field(description="How the records are offered.")] = "unknown"
    updates: Annotated[Updates, Field(description="How often new ones appear.")] = "unknown"
    keeps_only_recent: Annotated[
        bool, Field(description="True if old entries are removed from the website.")
    ] = False


class NoteOutsideHost(Strict):
    """Ask a person to review an unapproved outside website that seems to hold the records."""

    link_id: LinkId
    kind: DocumentKind
    name: SeriesName


class Finish(Strict):
    """End the survey when the likely places are covered."""

    summary: str = Field(max_length=500)


TOOLS: dict[str, type[BaseModel]] = {
    "open_page": OpenPage,
    "list_links": ListLinks,
    "set_police_page": SetPolicePage,
    "record_documents": RecordDocuments,
    "note_outside_host": NoteOutsideHost,
    "finish": Finish,
}
