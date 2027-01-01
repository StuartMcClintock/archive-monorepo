"""A CONNECT proxy that lets one container reach a fixed set of hosts and nothing else.

The model CLIs and Chromium open their own connections, so the pinned connector cannot constrain
them. Their containers have no route out; this proxy is the only exit. It sees TLS ciphertext and holds no credential.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import re
import sys
from collections.abc import Awaitable, Callable

from police_archive.network.connector import Resolver, UpstreamError, system_resolver
from police_archive.network.ip_policy import is_public_address
from police_archive.security.preflight import container_problems

# api.openai.com is left out on purpose: API-billed Codex traffic then has nowhere to go.
ALLOWED_HOSTS = {
    "openai": frozenset({"chatgpt.com", "auth.openai.com"}),
    "anthropic": frozenset({"api.anthropic.com", "platform.claude.com", "claude.ai"}),
}
MAX_HEADER_BYTES = 8_192
MAX_CONNECTIONS = 128  # For all tabs of the browser, or for a model CLI process per worker.
HEADER_TIMEOUT = 10.0
IDLE_TIMEOUT = 900.0

Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]
Opener = Callable[[str, int], Awaitable[Streams]]


class Refused(Exception):
    pass


class EgressProxy:
    def __init__(
        self,
        allowed_hosts: frozenset[str],
        resolver: Resolver = system_resolver,
        opener: Opener = asyncio.open_connection,
    ) -> None:
        self._allowed = allowed_hosts
        self._resolver = resolver
        self._opener = opener
        self._slots = asyncio.Semaphore(MAX_CONNECTIONS)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        remote: asyncio.StreamWriter | None = None
        try:
            async with self._slots:
                async with asyncio.timeout(HEADER_TIMEOUT):
                    host = self._target(await reader.readuntil(b"\r\n\r\n"))
                    upstream, remote = await self._connect(host)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await _tunnel((reader, writer), (upstream, remote))
        except Refused:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        except (OSError, UpstreamError, TimeoutError, asyncio.IncompleteReadError):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        except asyncio.LimitOverrunError:
            pass
        finally:
            for stream in (remote, writer):
                if stream:
                    with contextlib.suppress(OSError):
                        stream.close()
                        await stream.wait_closed()

    def _target(self, header: bytes) -> str:
        line = header.split(b"\r\n", 1)[0].decode("latin-1")
        match = re.fullmatch(r"CONNECT ([a-z0-9.-]{1,253}):443 HTTP/1\.[01]", line)
        if not match or match[1] not in self._allowed:
            raise Refused
        return match[1]

    async def _connect(self, host: str) -> Streams:
        """Connect to an address that was checked, not to a name that could resolve again."""
        addresses = await self._resolver(host)
        if not addresses or not all(is_public_address(address) for address in addresses):
            raise Refused
        for address in addresses[:4]:
            with contextlib.suppress(OSError):
                return await self._opener(address, 443)
        raise OSError("no address accepted a connection")


async def _tunnel(left: Streams, right: Streams) -> None:
    async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        while True:
            async with asyncio.timeout(IDLE_TIMEOUT):
                data = await source.read(65_536)
            if not data:
                return
            target.write(data)
            await target.drain()

    tasks = [
        asyncio.create_task(copy(left[0], right[1])),
        asyncio.create_task(copy(right[0], left[1])),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _serve(provider: str) -> None:
    proxy = EgressProxy(ALLOWED_HOSTS[provider])
    server = await asyncio.start_server(
        proxy.handle, "0.0.0.0", 8082, limit=MAX_HEADER_BYTES
    )
    async with server:
        await server.serve_forever()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="llm-egress-proxy")
    parser.add_argument("--llm-provider", choices=sorted(ALLOWED_HOSTS), required=True)
    provider = parser.parse_args(argv).llm_provider
    if problems := container_problems():
        sys.exit(f"egress proxy refused to start: {'; '.join(problems)}")
    asyncio.run(_serve(provider))


if __name__ == "__main__":
    main()
