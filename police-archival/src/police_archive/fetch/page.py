"""Reads one webpage for the scout or the finder. Nothing is written to disk."""

from __future__ import annotations

from police_archive.config import Limits
from police_archive.fetch.client import Fetched, Fetcher, FetchError
from police_archive.fetch.retry import Sleep, with_retries

HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})


async def read_page(
    fetcher: Fetcher, department_id: str, url: str, limits: Limits, sleep: Sleep
) -> tuple[Fetched, bytes]:
    async def attempt() -> tuple[Fetched, bytes]:
        data = bytearray()
        async with fetcher.stream(department_id, url, "page", limits) as (fetched, chunks):
            check_html(fetched.content_type, url)
            async for chunk in chunks:
                data += chunk
        return fetched, bytes(data)

    return await with_retries(attempt, limits, sleep)


def check_html(content_type: str | None, url: str) -> None:
    declared = (content_type or "").split(";", 1)[0].strip().lower()
    if declared not in HTML_TYPES:
        raise FetchError("not_a_page", "the address does not lead to a webpage", url=url)
