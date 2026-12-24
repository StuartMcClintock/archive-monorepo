"""The scout's complete tool surface. It has no way to download, to archive or to name a URL."""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import BaseModel, Field

from police_archive.agent.tools import LinkId, ListLinks, PageId
from police_archive.models import Strict

DocumentKind = Literal[
    "calls_for_service", "crime_statistics", "annual_report", "use_of_force", "stop_data",
    "policy_manual", "complaints", "surveillance_technology", "military_equipment",
    "other_records",
]
DOCUMENT_KINDS: tuple[str, ...] = get_args(DocumentKind)
Access = Literal["files", "table_on_page", "search_form", "login", "dashboard", "unknown"]
Updates = Literal["daily", "weekly", "monthly", "quarterly", "yearly", "irregular", "unknown"]


class OpenPage(Strict):
    """Open a link as a webpage. It becomes the current page."""

    link_id: LinkId


class SetPolicePage(Strict):
    """Name the opened page that is the main page of this police department or sheriff."""

    page_id: PageId


class RecordDocuments(Strict):
    """Record that an opened page publishes one kind of record, with a typical link from it."""

    page_id: PageId
    kind: DocumentKind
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
