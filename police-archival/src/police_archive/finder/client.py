"""Finder-side client. The finder has no route to the internet except the lookup service."""

from __future__ import annotations

import base64
import json
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from police_archive.config import SearchProvider
from police_archive.fetch.client import FetchError
from police_archive.fetch.page import check_html

_WAIT_SECONDS = 300.0  # The service paces requests, follows redirects and reads robots.txt.

# This provider is of no use for the rest of the run, but another one may be.
_NEXT = frozenset({"search_quota", "search_key_refused"})
_TROUBLE = frozenset({"search_failed", "timeout", "transport_error"})
_MAX_TROUBLE = 3  # In a row. Then the next provider is tried, if there is one.


class LookupClient:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self.searches: Counter[str] = Counter()  # Answered searches of each provider.
        self.on_switch: Callable[[str, str, str], None] = lambda old, why, new: None
        self._order: list[SearchProvider] = []  # Set by check(). The first one is in use.
        self._trouble = 0

    @classmethod
    def connect(cls, base_url: str) -> LookupClient:
        # trust_env=False: proxy variables must not be able to redirect this traffic.
        return cls(httpx.AsyncClient(base_url=base_url, trust_env=False, follow_redirects=False))

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def provider(self) -> SearchProvider | None:
        return self._order[0] if self._order else None

    async def check(
        self, wanted: str = "auto", free: Sequence[SearchProvider] = ()
    ) -> list[SearchProvider]:
        """Settle which search providers this run may use, in this order. Only "free" gives more
        than one, so that a run never spends money at a provider that nobody chose."""
        try:
            response = await self._client.get("/healthz", timeout=10)
            if response.status_code != 200 or response.json().get("service") != "lookup":
                raise FetchError("lookup_unavailable", "unexpected answer")
            with_key = list(response.json()["search"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise FetchError("lookup_unavailable", type(exc).__name__) from exc
        if wanted == "free":
            self._order = [name for name in dict.fromkeys(free) if name in with_key]
        else:
            self._order = [name for name in with_key if wanted in ("auto", name)][:1]
        if not self._order:
            raise FetchError("no_search_key", f"no key for {wanted}")
        return list(self._order)

    async def search(self, query: str) -> list[dict[str, str]]:
        while True:
            name = self.provider
            try:
                response = await self._post("/v1/search", {"provider": name, "query": query})
                break
            except FetchError as exc:
                if self.provider != name and exc.code in _NEXT | _TROUBLE:
                    continue  # Another agency's search failed too, and moved on in the meantime.
                self._trouble += exc.code in _TROUBLE
                useless = exc.code in _NEXT or self._trouble >= _MAX_TROUBLE
                if not useless or len(self._order) < 2:
                    raise
                self._trouble = 0
                self._order.pop(0)
                self.on_switch(str(name), exc.code, self._order[0])
        self._trouble = 0
        self.searches[str(name)] += 1
        try:
            return [
                {key: str(item[key]) for key in ("id", "url", "title", "description")}
                | {"search": str(name)}
                for item in response.json()["results"]
            ]
        except (ValueError, KeyError, TypeError) as exc:
            raise FetchError("bad_lookup_response", "unreadable results") from exc

    async def open(self, result: str) -> tuple[str, str | None, bytes]:
        """The final URL, the content type and the body of a webpage."""
        response = await self._post("/v1/open", {"result": result})
        try:
            meta = json.loads(base64.b64decode(response.headers["x-archive-meta"], validate=True))
            final_url, content_type = str(meta["final_url"]), meta["content_type"]
        except (ValueError, KeyError, TypeError) as exc:
            raise FetchError("bad_lookup_response", "missing or invalid metadata") from exc
        check_html(content_type, final_url)
        return final_url, content_type, response.content

    async def _post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        try:
            response = await self._client.post(path, json=body, timeout=_WAIT_SECONDS)
        except httpx.HTTPError as exc:
            raise FetchError("lookup_unavailable", type(exc).__name__, retryable=True) from exc
        if response.status_code == 200:
            return response
        try:
            data = response.json()
            raise FetchError(
                str(data["code"]),
                str(data["detail"]),
                retry_after=data["retry_after"],
                retryable=bool(data["retryable"]),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise FetchError("bad_lookup_response", "unreadable refusal") from exc
