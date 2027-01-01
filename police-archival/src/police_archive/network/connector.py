"""Outbound HTTPS with resolution, validation and connection as one operation.

The hostname is resolved once, every returned address is checked, and the TCP connection is
opened to one of those exact addresses. There is no second lookup for DNS rebinding to win.
TLS still verifies the certificate against the original hostname, because httpcore derives the
TLS server name from the request URL and not from the address the backend connects to.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol

import httpcore

from police_archive.network.ip_policy import is_public_address
from police_archive.network.url_policy import PolicyError, host_of, normalize_url

Resolver = Callable[[str], Awaitable[list[str]]]
MAX_HEADER_BYTES = 64_000


class UpstreamError(Exception):
    """Transport failure: resolution, connection, TLS, protocol or timeout."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


async def system_resolver(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UpstreamError("dns_failure", f"could not resolve {host}") from exc
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connects only to validated public addresses on port 443 for expected hosts."""

    def __init__(
        self,
        host: str,
        resolver: Resolver = system_resolver,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._host = host
        self._resolver = resolver
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host != self._host or port != 443:
            raise PolicyError("destination_mismatch", "connection target differs from request")
        addresses = await self._resolver(host)
        if not addresses:
            raise UpstreamError("dns_failure", f"no addresses for {host}")
        # One bad address condemns the whole answer: mixed answers are a rebinding signature.
        if not all(is_public_address(address) for address in addresses):
            raise PolicyError("nonpublic_address", f"{host} resolved to a non-public address")
        last_error: Exception | None = None
        for address in addresses[:4]:
            try:
                return await self._inner.connect_tcp(address, port, timeout, None, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        raise last_error or UpstreamError("connect_failure", host)

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise PolicyError("destination_mismatch", "unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


@dataclass
class UpstreamResponse:
    status: int
    headers: dict[str, str]  # Lowercase names; the first value wins for duplicates.
    body: AsyncIterator[bytes]
    waited: float = 0.0  # Seconds until the browser had a free tab.


class Upstream(Protocol):
    def open(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        body: bytes | None = None,
    ) -> Any:
        """Async context manager yielding an UpstreamResponse. Never follows redirects."""


class HttpsUpstream:
    """Single-request HTTPS client. No proxies, cookies, redirects or decompression."""

    def __init__(
        self,
        resolver: Resolver = system_resolver,
        inner: httpcore.AsyncNetworkBackend | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._resolver = resolver
        self._inner = inner
        self._ssl = ssl_context or ssl.create_default_context()

    @asynccontextmanager
    async def open(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        body: bytes | None = None,
    ) -> AsyncIterator[UpstreamResponse]:
        url = normalize_url(url)
        limits = dict.fromkeys(("connect", "read", "write", "pool"), timeout)
        try:
            async with (
                self._pool(host_of(url)) as pool,
                pool.stream(
                    method,
                    url,
                    headers=[(name.encode(), value.encode()) for name, value in headers.items()],
                    content=body,
                    extensions={"timeout": limits},
                ) as response,
            ):
                yield UpstreamResponse(
                    status=response.status,
                    headers=_headers(response.headers),
                    body=response.aiter_stream(),
                )
        except httpcore.TimeoutException as exc:
            raise UpstreamError("timeout", "upstream timed out") from exc
        except (httpcore.NetworkError, httpcore.ProtocolError, ssl.SSLError, OSError) as exc:
            raise UpstreamError("transport_error", type(exc).__name__) from exc


    def _new_pool(self, host: str) -> httpcore.AsyncConnectionPool:
        return httpcore.AsyncConnectionPool(
            ssl_context=self._ssl, max_connections=1,
            network_backend=PinnedBackend(host, self._resolver, self._inner))

    @asynccontextmanager
    async def _pool(self, host: str) -> AsyncIterator[httpcore.AsyncConnectionPool]:
        async with self._new_pool(host) as pool:
            yield pool


class KeptUpstream(HttpsUpstream):
    """Keeps its connection for the next request, for a service that limits new connections.

    For one trusted service, never for the websites. A new connection is checked like any other.
    """

    def __init__(
        self,
        resolver: Resolver = system_resolver,
        inner: httpcore.AsyncNetworkBackend | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(resolver, inner, ssl_context)
        self._pools: dict[str, httpcore.AsyncConnectionPool] = {}

    @asynccontextmanager
    async def _pool(self, host: str) -> AsyncIterator[httpcore.AsyncConnectionPool]:
        if host not in self._pools:
            self._pools[host] = self._new_pool(host)
        yield self._pools[host]

    async def aclose(self) -> None:
        while self._pools:
            await self._pools.popitem()[1].aclose()


def _headers(raw: Iterable[tuple[bytes, bytes]]) -> dict[str, str]:
    result: dict[str, str] = {}
    total = 0
    for name, value in raw:
        total += len(name) + len(value)
        if total > MAX_HEADER_BYTES:
            raise UpstreamError("headers_too_large", "upstream headers exceed the limit")
        result.setdefault(name.decode("latin-1").lower(), value.decode("latin-1"))
    return result
