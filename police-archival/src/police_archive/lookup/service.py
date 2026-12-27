"""Web search and page opening for the finder, with the search keys and its own route out.

The finder sends words, or the id of an earlier search result. It can never name an address, so a
misled finder cannot carry data to a website of an attacker's choice. Pages are opened without
scripts, only at public addresses, and only if robots.txt admits it. Runs in the gateway image;
pages are parsed in the finder, not here.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
import zlib
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path

import uvicorn
from pydantic import Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from police_archive.config import ConfigError, SearchProvider, Settings, load_settings
from police_archive.lookup.providers import PROVIDERS, RESULTS_PER_SEARCH, secret_name
from police_archive.models import Strict
from police_archive.network.connector import HttpsUpstream, Upstream, UpstreamError
from police_archive.network.robots import MAX_ROBOTS_BYTES, parse_robots
from police_archive.network.throttle import HostThrottle, parse_retry_after
from police_archive.network.url_policy import (
    PolicyError,
    host_of,
    normalize_url,
    resolve_reference,
)
from police_archive.security.preflight import (
    SecurityConfigurationError,
    container_problems,
    forbidden_credentials,
    require_live_opt_in,
)
from police_archive.util import read_regular

SECRETS = Path("/run/secrets")
META_HEADER = "x-archive-meta"
MAX_KNOWN_RESULTS = 5_000
MAX_SEARCH_BYTES = 2_000_000
MAX_REQUEST_BYTES = 4_000
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


class LookupFailure(Exception):
    def __init__(
        self, code: str, detail: str, *, retryable: bool = False, retry_after: float | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail
        self.retryable, self.retry_after = retryable, retry_after
        self.status = status  # The website's HTTP status, if that is the failure.


class SearchRequest(Strict):
    provider: SearchProvider
    query: str = Field(min_length=3, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")


class OpenRequest(Strict):
    result: str = Field(pattern=r"^R\d{1,9}$")


class LookupCore:
    def __init__(
        self,
        settings: Settings,
        keys: Mapping[SearchProvider, str],
        upstream: Upstream,
        throttle: HostThrottle | None = None,
    ) -> None:
        self._limits = settings.limits
        self._ceiling = settings.finder.search_ceiling
        self._agent = settings.run.user_agent
        self._keys = dict(keys)
        self._upstream = upstream
        self._throttle = throttle or HostThrottle()
        self._searches = 0
        self._count = 0
        self._known: OrderedDict[str, str] = OrderedDict()

    @property
    def providers(self) -> list[SearchProvider]:
        return [name for name in PROVIDERS if name in self._keys]

    async def search(self, name: SearchProvider, query: str) -> list[dict[str, str]]:
        if name not in self._keys:
            raise LookupFailure("no_search_key", f"{secret_name(name)} is empty")
        if self._ceiling is not None and self._searches >= self._ceiling:
            raise LookupFailure(
                "search_ceiling", "restart the lookup service to reset finder.search_ceiling"
            )
        self._searches += 1
        provider = PROVIDERS[name]
        call = provider.call(query, self._keys[name])
        # Brave's entry plan allows one a second, and Tavily's 100 a minute. The others allow more.
        await self._throttle.wait(host_of(call.url), 1.1)
        status, sent, body = await self._get(
            call.url, call.headers, MAX_SEARCH_BYTES, call.method, call.body
        )
        if status in provider.refused:
            raise LookupFailure("search_key_refused", "the search provider refused the key")
        words = provider.used_up_words
        if status in provider.used_up or (status != 200 and words and words in body.lower()):
            raise LookupFailure("search_quota", "the search provider reports a used-up plan")
        if status != 200:
            raise LookupFailure(
                "search_failed",
                f"the search provider returned {status}",
                retryable=status == 429 or status >= 500,
                retry_after=parse_retry_after(sent.get("retry-after")),
            )
        try:
            found = provider.items(json.loads(body))
            return [entry for item in found[:RESULTS_PER_SEARCH] if (entry := self._remember(item))]
        except (ValueError, KeyError, AttributeError, TypeError) as exc:
            raise LookupFailure("search_failed", "unreadable search answer") from exc

    def _remember(self, item: dict[str, object]) -> dict[str, str] | None:
        address = str(item.get("url") or "")
        try:
            url = normalize_url(_https(address))
        except PolicyError:
            return None
        self._count += 1
        name = f"R{self._count}"
        self._known[name] = url
        if len(self._known) > MAX_KNOWN_RESULTS:
            self._known.popitem(last=False)
        return {
            "id": name,
            "url": url,
            "title": str(item.get("title") or "")[:300],
            "description": str(item.get("description") or "")[:600],
        }

    async def open(self, result: str) -> tuple[dict[str, object], bytes]:
        url = self._known.get(result)
        if url is None:
            raise LookupFailure("unknown_result", "only results of a search can be opened")
        return await self.fetch_page(url)

    async def fetch_page(self, address: str) -> tuple[dict[str, object], bytes]:
        """Shared with the standalone verifier. No route exposes this to a finder."""
        url = normalize_url(address)
        redirects: list[str] = []
        while True:
            await self._check_robots(url)
            await self._throttle.wait(host_of(url), self._limits.min_request_interval_seconds)
            status, sent, body = await self._get(url, self._headers(), self._limits.max_page_bytes)
            if status not in _REDIRECTS:
                break
            redirects.append(url)
            if len(redirects) > self._limits.max_redirects:
                raise LookupFailure("too_many_redirects", "redirect limit reached")
            url = _follow(url, sent)
        if status != 200:
            raise LookupFailure("http_error", f"the website returned {status}", status=status)
        meta = {
            "final_url": url,
            "redirects": redirects,
            "content_type": sent.get("content-type"),
        }
        return meta, body

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self._agent,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Encoding": "identity",
        }

    async def _check_robots(self, url: str) -> None:
        """Missing rules allow. A refusal or a failure denies, as in the gateway."""
        robots = f"https://{host_of(url)}/robots.txt"
        for _ in range(self._limits.max_redirects + 1):
            await self._throttle.wait(
                host_of(robots), self._limits.min_request_interval_seconds
            )
            status, sent, body = await self._get(robots, self._headers(), MAX_ROBOTS_BYTES)
            if status in _REDIRECTS:
                robots = _follow(robots, sent)
                continue
            denied = status in (401, 403, 429) or status >= 500
            if status == 200:
                denied = not parse_robots(body.decode("utf-8", "replace"), self._agent).allows(url)
            if denied:
                break
            return
        raise LookupFailure("robots_disallowed", "robots.txt does not admit this address")

    async def _get(
        self,
        url: str,
        headers: dict[str, str],
        limit: int,
        method: str = "GET",
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """One request. The connector resolves once and connects to public addresses only."""
        timeout = self._limits.request_timeout_seconds
        try:
            async with (
                asyncio.timeout(timeout),
                self._upstream.open(method, url, headers, timeout, body) as response,
            ):
                data = await _read(response.body, limit)
                return response.status, response.headers, _plain(response.headers, data, limit)
        except PolicyError as exc:
            raise LookupFailure(exc.code, exc.detail) from exc
        except UpstreamError as exc:
            raise LookupFailure(exc.code, "the request failed", retryable=True) from exc
        except TimeoutError as exc:
            raise LookupFailure("timeout", "no answer in time", retryable=True) from exc


def _https(address: str) -> str:
    """Many small sites are listed with http://. Only the HTTPS form is ever requested."""
    return re.sub(r"^http://", "https://", address, flags=re.IGNORECASE)


def _follow(url: str, headers: dict[str, str]) -> str:
    return resolve_reference(url, _https(headers.get("location", "")))


async def _read(chunks: AsyncIterator[bytes], limit: int) -> bytes:
    data = bytearray()
    async for chunk in chunks:
        data += chunk
        if len(data) > limit:
            raise LookupFailure("response_too_large", f"body exceeds {limit} bytes")
    return bytes(data)


def _plain(headers: dict[str, str], data: bytes, limit: int) -> bytes:
    """Some servers compress whatever the request says. The limit holds for the unpacked size."""
    encoding = headers.get("content-encoding", "identity").strip().lower()
    if encoding in ("", "identity") or not data:
        return data
    if encoding != "gzip":
        raise LookupFailure("content_encoding", "unsupported transfer encoding")
    unpacker = zlib.decompressobj(31)
    try:
        plain = unpacker.decompress(data, limit)
    except zlib.error as exc:
        raise LookupFailure("content_encoding", "damaged compressed answer") from exc
    if unpacker.unconsumed_tail:
        raise LookupFailure("response_too_large", f"body exceeds {limit} bytes")
    return plain


def create_app(core: LookupCore) -> Starlette:
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok", "service": "lookup", "search": core.providers})

    def answer[T: Strict](
        model: type[T], act: Callable[[T], object]
    ) -> Callable[[Request], object]:
        async def endpoint(request: Request) -> Response:
            body = bytearray()
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_REQUEST_BYTES:
                    return _refusal(LookupFailure("bad_request", "request too large"))
            try:
                return await act(model.model_validate_json(bytes(body)))  # type: ignore[misc]
            except ValidationError:
                return _refusal(LookupFailure("bad_request", "invalid request"))
            except LookupFailure as exc:
                return _refusal(exc)
            except PolicyError as exc:
                return _refusal(LookupFailure(exc.code, exc.detail))

        return endpoint

    async def search(request: SearchRequest) -> Response:
        return JSONResponse({"results": await core.search(request.provider, request.query)})

    async def open_result(request: OpenRequest) -> Response:
        meta, body = await core.open(request.result)
        encoded = base64.b64encode(json.dumps(meta).encode()).decode("ascii")
        return Response(
            body, media_type="application/octet-stream", headers={META_HEADER: encoded}
        )

    return Starlette(
        routes=[
            Route("/healthz", health, methods=["GET"]),
            Route("/v1/search", answer(SearchRequest, search), methods=["POST"]),
            Route("/v1/open", answer(OpenRequest, open_result), methods=["POST"]),
        ]
    )


def _refusal(failure: LookupFailure) -> JSONResponse:
    return JSONResponse(
        {
            "code": failure.code,
            "detail": failure.detail,
            "retryable": failure.retryable,
            "retry_after": failure.retry_after,
        },
        status_code=502 if failure.retryable else 403,
    )


def load_keys(folder: Path = SECRETS) -> dict[SearchProvider, str]:
    """The keys that are set. An empty file means that this provider is not used."""
    keys: dict[SearchProvider, str] = {}
    for provider in PROVIDERS:
        name = secret_name(provider)
        try:
            key = read_regular(folder / name, 4096).decode("ascii").strip()
        except (ValueError, OSError) as exc:
            raise ConfigError(f"the search key {name} is not readable") from exc
        if key and not re.fullmatch(r"[\x21-\x7e]{8,500}", key):
            raise ConfigError(f"the {name} secret is malformed")
        if key:
            keys[provider] = key
    if not keys:
        raise ConfigError("no search key is set: " + " or ".join(map(secret_name, PROVIDERS)))
    return keys


def main() -> None:
    try:
        require_live_opt_in(os.environ)
        problems = container_problems() + forbidden_credentials(os.environ)
        if problems:
            raise SecurityConfigurationError(problems)
        settings = load_settings(
            Path(os.environ.get("POLICE_ARCHIVE_SETTINGS", "/config/collection.yaml"))
        )
        keys = load_keys()
    except (ConfigError, SecurityConfigurationError) as exc:
        sys.exit(f"lookup refused to start: {exc}")
    core = LookupCore(settings, keys, HttpsUpstream())
    # Binds inside the container only; Compose publishes no ports.
    uvicorn.run(
        create_app(core), host="0.0.0.0", port=8084, access_log=False, server_header=False
    )


if __name__ == "__main__":
    main()
