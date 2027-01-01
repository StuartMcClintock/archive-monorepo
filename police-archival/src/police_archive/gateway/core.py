"""Gateway request handling: policy, robots, pacing, redirects and size limits.

The caller names a department and a URL. Which hosts that department may use comes only from the
configuration file this process loaded for itself.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import Field

from police_archive.config import Configuration, Limits
from police_archive.models import Strict
from police_archive.network.connector import UpstreamError, UpstreamResponse
from police_archive.network.robots import (
    ALLOW_ALL,
    DENY_ALL,
    MAX_ROBOTS_BYTES,
    RobotsPolicy,
    parse_robots,
)
from police_archive.network.throttle import HostThrottle, parse_retry_after
from police_archive.network.url_policy import (
    HostsAndDomains,
    PolicyError,
    check_allowed,
    host_of,
    over_https,
    resolve_reference,
)

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_ROBOTS_TTL_SECONDS = 3600


class FetchRequest(Strict):
    department_id: str = Field(max_length=64)
    url: str = Field(max_length=2048)
    kind: Literal["page", "document"]
    etag: str | None = Field(None, max_length=512, pattern=r"^[\x20-\x7e]*$")
    last_modified: str | None = Field(None, max_length=100, pattern=r"^[\x20-\x7e]*$")


class SiteUpstream(Protocol):
    def open(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        *,
        render: bool = False,
    ) -> Any:
        """Async context manager yielding an UpstreamResponse. Never follows redirects.

        With `render`, the body of a page is its content after its scripts ran.
        """


class GatewayError(Exception):
    """A structured refusal or failure returned to the collector."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        url: str | None = None,
        upstream_status: int | None = None,
        retry_after: float | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.url = url
        self.upstream_status = upstream_status
        self.retry_after = retry_after
        self.retryable = retryable


@dataclass
class GatewayResponse:
    final_url: str
    redirects: list[str]
    not_modified: bool
    content_type: str | None = None
    content_disposition: str | None = None
    content_length: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    waited: float = 0.0  # Seconds until the browser had a free tab, redirects included.
    body: AsyncIterator[bytes] = field(default_factory=lambda: _empty())


def _leads_to_http(response: UpstreamResponse) -> bool:
    return response.headers.get("location", "").strip().lower().startswith("http://")


async def _empty() -> AsyncIterator[bytes]:
    return
    yield b""  # pragma: no cover - makes this an async generator


async def _bounded(chunks: AsyncIterator[bytes], limit: int) -> AsyncIterator[bytes]:
    total = 0
    async for chunk in chunks:
        total += len(chunk)
        if total > limit:
            raise GatewayError("response_too_large", f"body exceeds {limit} bytes")
        yield chunk


class GatewayCore:
    def __init__(
        self,
        configuration: Configuration,
        upstream: SiteUpstream,
        throttle: HostThrottle | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._configuration = configuration
        self._rules = configuration.site_rules()
        self._upstream = upstream
        self._throttle = throttle or HostThrottle()
        self._clock = clock
        self._robots: dict[str, tuple[float, RobotsPolicy]] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self._user_agent = configuration.settings.run.user_agent

    @asynccontextmanager
    async def fetch(self, request: FetchRequest) -> AsyncIterator[GatewayResponse]:
        department = self._configuration.department(request.department_id)
        if department is None:
            raise GatewayError("unknown_department", "department is not configured")
        limits = self._configuration.limits_for(department)
        size_limit = (
            limits.max_page_bytes
            if request.kind == "page"
            # The collector asks for less at first, and checks that itself.
            else max(limits.max_download_bytes, limits.max_large_file_bytes)
        )
        total_timeout = (
            limits.request_timeout_seconds
            if request.kind == "page"
            else limits.download_timeout_seconds
        )
        hosts = self._rules[department.id].hosts_for(request.url)
        redirects: list[str] = []
        waited = 0.0
        try:
            current = check_allowed(request.url, hosts)
            while True:
                next_url: str | None = None
                await self._enforce_robots(current, hosts, limits)
                await self._pace(current, limits)
                # The deadline starts after pacing: queueing is not the server being slow.
                async with (
                    asyncio.timeout(total_timeout),
                    self._upstream.open(
                        "GET",
                        current,
                        self._headers(request),
                        limits.request_timeout_seconds,
                        render=request.kind == "page",
                    ) as response,
                ):
                    waited += response.waited
                    if response.status in _REDIRECTS:
                        next_url = self._redirect_target(current, response, hosts)
                        if next_url in (current, *redirects) and _leads_to_http(response):
                            raise GatewayError("redirect_refused", "only offered without HTTPS")
                    else:
                        accepted = self._accept(response, current, redirects, size_limit)
                        accepted.waited = waited
                        yield accepted
                if next_url is None:
                    return
                redirects.append(current)
                if len(redirects) > limits.max_redirects:
                    raise GatewayError("too_many_redirects", "redirect limit reached")
                current = next_url
        except PolicyError as exc:
            raise GatewayError(exc.code, exc.detail, url=exc.url) from exc
        except UpstreamError as exc:
            raise GatewayError(exc.code, exc.detail, retryable=True) from exc
        except TimeoutError as exc:
            raise GatewayError("timeout", "request deadline exceeded", retryable=True) from exc

    def _headers(self, request: FetchRequest) -> dict[str, str]:
        headers = {"User-Agent": self._user_agent}  # The browser adds this to its own.
        if request.etag:
            headers["If-None-Match"] = request.etag
        if request.last_modified:
            headers["If-Modified-Since"] = request.last_modified
        return headers

    def _redirect_target(
        self, current: str, response: UpstreamResponse, hosts: frozenset[str]
    ) -> str:
        location = response.headers.get("location")
        if not location:
            raise GatewayError("invalid_redirect", "redirect without a Location header")
        try:
            return check_allowed(
                resolve_reference(current, over_https(current, location)), hosts)
        except PolicyError as exc:
            if exc.code == "host_not_approved":
                raise GatewayError("redirect_not_approved", exc.detail, url=exc.url) from exc
            raise GatewayError(
                "redirect_refused", f"{exc.code}: {exc.detail}", url=exc.url
            ) from exc

    def _accept(
        self, response: UpstreamResponse, url: str, redirects: list[str], size_limit: int
    ) -> GatewayResponse:
        headers = response.headers
        if response.status == 304:
            return GatewayResponse(final_url=url, redirects=list(redirects), not_modified=True)
        if response.status in (429, 503):
            retry_after = parse_retry_after(headers.get("retry-after"))
            for name in self._paced_as(host_of(url)):
                self._throttle.defer(name, min(retry_after or 0.0, 3600.0))
            raise GatewayError(
                "rate_limited" if response.status == 429 else "http_error",
                f"upstream returned {response.status}",
                upstream_status=response.status,
                retry_after=retry_after,
                retryable=True,
            )
        if response.status != 200:
            raise GatewayError(
                "http_error",
                f"upstream returned {response.status}",
                upstream_status=response.status,
                retryable=response.status >= 500,
            )
        if headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
            raise GatewayError("content_encoding", "compressed transfer is not supported")
        raw_length = headers.get("content-length", "")
        length = int(raw_length) if raw_length.isascii() and raw_length.isdigit() else None
        if length is not None and length > size_limit:
            raise GatewayError("response_too_large", f"declared size exceeds {size_limit} bytes")
        return GatewayResponse(
            final_url=url,
            redirects=list(redirects),
            not_modified=False,
            content_type=headers.get("content-type"),
            content_disposition=headers.get("content-disposition"),
            content_length=length,
            etag=headers.get("etag"),
            last_modified=headers.get("last-modified"),
            body=_bounded(response.body, size_limit),
        )

    async def _pace(self, url: str, limits: Limits) -> None:
        host = host_of(url)
        cached = self._robots.get(host)
        crawl_delay = (cached[1].crawl_delay if cached else None) or 0.0
        interval = max(limits.min_request_interval_seconds, min(crawl_delay, 60.0))
        await self._wait(host, interval, limits)

    async def _wait(self, host: str, interval: float, limits: Limits) -> None:
        for name in self._paced_as(host):
            await self._throttle.wait(
                name, interval if name == host else limits.min_request_interval_seconds)

    def _paced_as(self, host: str) -> list[str]:
        """Towns at the same company share its servers, so they also take turns there."""
        return [host, *(name for name in self._configuration.settings.meeting_services
                        if host.endswith(f".{name}"))]

    async def _enforce_robots(self, url: str, hosts: HostsAndDomains, limits: Limits) -> None:
        host = host_of(url)
        async with self._robots_locks.setdefault(host, asyncio.Lock()):
            cached = self._robots.get(host)
            if cached is None or self._clock() - cached[0] > _ROBOTS_TTL_SECONDS:
                policy = await self._load_robots(host, hosts, limits)
                self._robots[host] = (self._clock(), policy)
            else:
                policy = cached[1]
        if not policy.allows(url):
            raise GatewayError("robots_disallowed", f"robots policy for {host} disallows this URL")

    async def _load_robots(
        self, host: str, hosts: HostsAndDomains, limits: Limits
    ) -> RobotsPolicy:
        """Missing robots.txt allows and refusal denies.

        Server errors and network failures also stop the request, but as a retryable error that is
        not cached, so one bad moment does not close a host for the whole cache lifetime.
        """
        known = hosts
        hosts = hosts.and_below(self._configuration.settings.robots_domains)
        url = f"https://{host}/robots.txt"
        headers = {"User-Agent": self._user_agent}
        for _ in range(limits.max_redirects + 1):
            if host_of(url) not in known and not url.endswith("/robots.txt"):
                return DENY_ALL  # Nothing else is read there.
            await self._wait(host_of(url), limits.min_request_interval_seconds, limits)
            try:
                async with (
                    asyncio.timeout(limits.request_timeout_seconds),
                    self._upstream.open(
                        "GET", url, headers, limits.request_timeout_seconds
                    ) as response,
                ):
                    if response.status in _REDIRECTS:
                        location = response.headers.get("location", "")
                        url = check_allowed(
                            resolve_reference(url, over_https(url, location)), hosts)
                        continue
                    if response.status in (401, 403):
                        return DENY_ALL
                    if response.status == 429 or response.status >= 500:
                        raise GatewayError(
                            "robots_unavailable",
                            f"robots.txt for {host} returned {response.status}",
                            retry_after=parse_retry_after(response.headers.get("retry-after")),
                            retryable=True,
                        )
                    if response.status != 200:
                        return ALLOW_ALL
                    data = bytearray()
                    async for chunk in response.body:
                        data += chunk
                        if len(data) > MAX_ROBOTS_BYTES:
                            break
                    text = bytes(data[:MAX_ROBOTS_BYTES]).decode("utf-8", errors="replace")
                    return parse_robots(text, self._user_agent)
            except PolicyError as exc:
                if exc.code == "nonpublic_address":
                    raise
                return DENY_ALL
            except (UpstreamError, TimeoutError) as exc:
                raise GatewayError(
                    "robots_unavailable", f"robots.txt for {host} unreachable", retryable=True
                ) from exc
        return DENY_ALL
