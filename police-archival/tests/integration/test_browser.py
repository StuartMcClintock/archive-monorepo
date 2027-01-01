"""The whole way from the gateway through a real Chromium to an invented website and back.

Runs only when POLICE_ARCHIVE_TEST_CHROMIUM names a Chromium or Chrome program. The browser uses a new,
empty profile. Its proxy hands every connection to the website in this file, so nothing leaves the
computer, and an address on any other host is refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import os
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Literal

import httpcore
import uvicorn

from police_archive.browser.cdp import BrowserError
from police_archive.browser.chromium import Chromium
from police_archive.browser.service import create_app, tabs_from
from police_archive.config import Configuration, Department, Limits, Settings
from police_archive.gateway.browser import BrowserUpstream
from police_archive.gateway.core import FetchRequest, GatewayCore, GatewayError
from police_archive.network.egress_proxy import EgressProxy

PROGRAM = os.environ.get("POLICE_ARCHIVE_TEST_CHROMIUM", "")
FILE = bytes(range(256)) * 4000  # About 1 MB, so it takes several chunks.
PAGE = """<!DOCTYPE html><title>Logs</title><img src="/logo.png"><p id=list>loading</p>
<iframe src="https://evil.example/frame"></iframe>
<script src="/app.js"></script><script src="https://evil.example/x.js"></script>"""
APP = """alert('hello'); document.cookie = 'seen=1; path=/';
fetch('/data.json').then(r => r.json()).then(d => setTimeout(() => {
  document.getElementById('list').innerHTML = d.map(n => `<a href="/files/${n}">${n}</a>`).join('');
}, 300));
Object.defineProperty(document, 'doctype', {get() { throw new Error('tampered'); }});
fetch('/form', {method: 'POST', body: 'x'}).catch(() => 0);"""


class Site:
    """A small HTTPS server on a Unix socket."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.hosts: list[str] = []
        self.open = self.most = 0  # Slow pages at the same time.

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]

    def reply(self, path: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        html = {"content-type": "text/html; charset=utf-8"}
        if path == "/robots.txt":
            return 200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /private\n"
        if path == "/logs":
            return 200, html | {"etag": '"page"'}, PAGE.encode()
        if path == "/app.js":
            return 200, {"content-type": "text/javascript"}, APP.encode()
        if path == "/data.json":
            return 200, {"content-type": "application/json"}, b'["q1.pdf", "q2.pdf"]'
        if path == "/files/q1.pdf":
            if headers.get("if-none-match") == '"one"':
                return 304, {"etag": '"one"'}, b""
            return 200, {"content-type": "application/pdf", "etag": '"one"'}, FILE
        if path == "/files/list.csv":
            kind = {"content-type": "text/csv", "content-disposition": "attachment"}
            if "gzip" in headers["accept-encoding"]:
                return 200, kind | {"content-encoding": "gzip"}, gzip.compress(FILE)
            return 200, kind, FILE
        if path == "/files/short.pdf":
            return 200, {"content-type": "application/pdf", "content-length": "999999"}, b"%PDF"
        if path == "/files/always.gz.csv":
            return 200, {"content-type": "text/csv", "content-encoding": "gzip"}, gzip.compress(FILE)
        if path == "/files/chunks.pdf":
            kind = {"content-type": "application/pdf", "transfer-encoding": "chunked"}
            return 200, kind, b"4\r\n%PDF\r\n0\r\n\r\n"
        if path == "/old":
            return 302, {"location": "/logs"}, b""
        if path == "/away":
            return 302, {"location": "https://evil.example/"}, b""
        if path == "/to-private":
            return 200, html, b"<script>location.href = '/private/x'</script>"
        if path == "/reload":
            script = b"<script>if (!document.cookie) {document.cookie='a=1'; location.reload()}"
            return 200, html, script + b" else document.write('second visit')</script>"
        if path.startswith("/slow/"):
            script = b"<p>soon<script>fetch('/wait' + location.pathname).then(() => {"
            script += b"document.querySelector('p').textContent = 'done'})</script>"
            return 200, html, script
        if path == "/refused":
            return 403, html, b"<script>fetch('/ran-anyway')</script>"
        return 404, html, b"nothing"

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            path = head[0].split(" ")[1]
            headers = {k.lower(): v for k, _, v in (line.partition(": ") for line in head[1:] if line)}
            self.requests.append((path, headers))
            if path.startswith("/wait/"):
                self.open += 1
                self.most = max(self.most, self.open)
                await asyncio.sleep(1)
                self.open -= 1
            status, answer, body = self.reply(path, headers)
            answer = {"connection": "close"} | answer
            if "transfer-encoding" not in answer:
                answer = {"content-length": str(len(body))} | answer
            lines = [f"HTTP/1.1 {status} X", *(f"{k}: {v}" for k, v in answer.items()), "", ""]
            writer.write("\r\n".join(lines).encode() + body)
            await writer.drain()
            writer.close()
        except (OSError, asyncio.IncompleteReadError):
            pass


@unittest.skipUnless(PROGRAM, "POLICE_ARCHIVE_TEST_CHROMIUM is not set")
class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir="/tmp")  # Socket paths must be short.
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        flag = self.certificate(root)
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(root / "cert.pem", root / "key.pem")
        self.site = Site()
        website = await asyncio.start_unix_server(self.site.handle, root / "site", ssl=context)

        async def resolver(host: str) -> list[str]:
            self.site.hosts.append(host)
            return ["93.184.216.34"]

        async def opener(_address: str, _port: int) -> Any:
            return await asyncio.open_unix_connection(root / "site")

        proxy = EgressProxy(frozenset({"pd.example"}), resolver, opener)
        way_out = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        port = way_out.sockets[0].getsockname()[1]
        self.chromium = Chromium(PROGRAM, f"http://127.0.0.1:{port}", [flag, "--use-mock-keychain"])
        server = uvicorn.Server(
            uvicorn.Config(create_app(self.chromium), uds=str(root / "browser"), log_level="error")
        )
        serving = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        department = Department(
            id="x-pd", name="X", city="X", state="CA",
            seed_urls=["https://pd.example/logs"], approved_hosts=["pd.example"],
        )
        limits = Limits(min_request_interval_seconds=0, request_timeout_seconds=20)
        self.gateway = GatewayCore(
            Configuration(settings=Settings(schema_version=1, limits=limits, hard_limits=limits), departments=[department]),
            BrowserUpstream(pool=httpcore.AsyncConnectionPool(uds=str(root / "browser"))),
        )

        async def stop() -> None:
            server.should_exit = True
            await serving
            website.close()
            way_out.close()

        self.addAsyncCleanup(stop)

    @staticmethod
    def certificate(root: Path) -> str:
        """A certificate for this test only, and the flag that makes this Chromium accept it."""
        def openssl(*arguments: str, data: bytes | None = None) -> bytes:
            command = ["openssl", *arguments]
            return subprocess.run(command, input=data, capture_output=True, check=True).stdout

        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=pd.example",
                "-addext", "subjectAltName=DNS:pd.example",
                "-keyout", str(root / "key.pem"), "-out", str(root / "cert.pem"))
        public = openssl("x509", "-in", str(root / "cert.pem"), "-pubkey", "-noout")
        digest = openssl("dgst", "-sha256", "-binary", data=openssl("pkey", "-pubin", "-outform", "der", data=public))
        return f"--ignore-certificate-errors-spki-list={openssl('base64', data=digest).decode().strip()}"

    async def get(self, path: str, kind: Literal["page", "document"], etag: str | None = None) -> Any:
        url = path if path.startswith("https:") else f"https://pd.example{path}"
        async with self.gateway.fetch(
            FetchRequest(department_id="x-pd", url=url, kind=kind, etag=etag)
        ) as response:
            return response, b"".join([chunk async for chunk in response.body])

    async def refused(self, path: str, kind: Literal["page", "document"]) -> GatewayError:
        with self.assertRaises(GatewayError) as caught:
            await self.get(path, kind)
        return caught.exception

    async def test_a_page_is_read_after_its_scripts_ran(self) -> None:
        response, body = await self.get("/old", "page")
        self.assertEqual(response.final_url, "https://pd.example/logs")
        self.assertIn(b'<a href="/files/q1.pdf">q1.pdf</a>', body)
        self.assertTrue(body.startswith(b"<!DOCTYPE html>"))  # The page's tampering had no effect.
        self.assertEqual(response.content_type, "text/html; charset=utf-8")
        self.assertNotIn("/logo.png", self.site.paths())
        self.assertEqual(set(self.site.hosts), {"pd.example"})  # evil.example was never looked up.
        for path, headers in self.site.requests:
            self.assertTrue(headers["user-agent"].endswith(" police-archive/0.1"), path)
            self.assertIn("Chrome/", headers["user-agent"])

    async def test_files_arrive_unchanged(self) -> None:
        response, body = await self.get("/files/q1.pdf", "document")
        self.assertEqual((body == FILE, response.content_length, response.etag), (True, len(FILE), '"one"'))
        self.assertEqual((await self.get("/files/q1.pdf", "page"))[1], FILE)
        response, body = await self.get("/files/list.csv", "document")
        self.assertEqual((body == FILE, response.content_length), (True, len(FILE)))
        self.assertEqual((await self.get("/files/list.csv", "page"))[1], FILE)
        self.assertEqual((await self.get("/files/chunks.pdf", "document"))[1], b"%PDF")
        response, body = await self.get("/files/q1.pdf", "document", etag='"one"')
        self.assertEqual((response.not_modified, body), (True, b""))
        raw = (await self.get("/logs", "document"))[1]
        self.assertEqual(raw, PAGE.encode())  # A page that is archived is archived as published.

    async def test_a_download_that_breaks_off_is_an_error(self) -> None:
        error = await self.refused("/files/short.pdf", "document")
        self.assertEqual((error.code, error.retryable), ("transport_error", True))
        error = await self.refused("/files/always.gz.csv", "document")  # Cannot be checked.
        self.assertIn("CONTENT_DECODING", error.detail)

    async def test_the_gateway_decides_about_every_new_address(self) -> None:
        self.assertEqual((await self.refused("/away", "page")).code, "redirect_not_approved")
        self.assertEqual((await self.refused("/to-private", "page")).code, "robots_disallowed")
        self.assertNotIn("/private/x", self.site.paths())
        self.assertIn(b"second visit", (await self.get("/reload", "page"))[1])

    async def test_a_refusal_is_final(self) -> None:
        error = await self.refused("/refused", "page")
        self.assertEqual((error.code, error.upstream_status), ("http_error", 403))
        self.assertEqual(self.site.paths(), ["/robots.txt", "/refused"])

    async def test_pages_wait_for_a_free_tab(self) -> None:
        async def waits(tabs: int) -> list[float]:
            self.site.most = 0
            self.chromium._tabs = asyncio.Semaphore(tabs)
            found = await asyncio.gather(*(self.get(f"/slow/{n}", "page") for n in range(12)))
            self.assertTrue(all(b"done" in body for _, body in found))
            return sorted(response.waited for response, _ in found)

        await self.get("/logs", "page")  # Chromium and robots.txt are ready.
        few = await waits(4)
        self.assertEqual(self.site.most, 4)
        self.assertLess(few[3], 0.5)
        self.assertGreater(few[4], 1)
        self.assertGreater(few[-1], 2)
        # All at once. Chromium itself opens at most six connections to one website.
        self.assertLess((await waits(12))[-1], 0.5)

    async def test_closing_a_session_leaves_the_others_alone(self) -> None:
        self.chromium._most_sessions = 2
        connection = await self.chromium._running()

        async def contexts() -> int:
            await asyncio.sleep(0.2)
            return len((await connection.send("Target.getBrowserContexts"))["browserContextIds"])
        await self.get("/reload", "page")  # Its cookie is there now.
        for host in ("one", "two", "three"):
            async with self.chromium._tab(connection, host):
                self.assertIn(b"q1.pdf", (await self.get("/logs", "page"))[1])
        self.assertEqual(await contexts(), 2)
        before = self.site.paths().count("/reload")
        self.assertIn(b"second visit", (await self.get("/reload", "page"))[1])
        self.assertEqual(self.site.paths().count("/reload"), before + 1)  # Still the same session.

    async def test_chromium_is_started_again_after_a_crash(self) -> None:
        await self.get("/logs", "page")
        connection = self.chromium._connection
        assert connection
        connection._process.kill()
        await asyncio.sleep(0.5)
        self.assertIn("Chrome/", await self.chromium.check())
        self.assertIn(b"q1.pdf", (await self.get("/logs", "page"))[1])


class FakeConnection:
    """Answers the commands about sessions and tabs, and remembers them."""

    def __init__(self) -> None:
        self.closed = False
        self.sent: list[tuple[str, str]] = []
        self.open: dict[str, str] = {}  # The session of each tab.
        self.broken = ""  # The command that fails.
        self.number = 0

    async def send(self, method: str, params: dict[str, Any] | None = None,
                   session: str | None = None) -> dict[str, Any]:
        await asyncio.sleep(0)
        params = params or {}
        context = params.get("browserContextId", "")
        self.sent.append((method.partition(".")[2], context))
        if method.endswith(self.broken or "-"):
            raise BrowserError("browser_command_failed", "synthetic")
        self.number += 1
        if method == "Target.createTarget":
            self.open[f"T{self.number}"] = context
        if method == "Target.closeTarget":
            del self.open[params["targetId"]]
        if method == "Target.disposeBrowserContext":
            assert context not in self.open.values(), "closed under an open page"
        return {"browserContextId": f"C{self.number}", "targetId": f"T{self.number}",
                "sessionId": f"S{self.number}"}

    def forget(self, session: str) -> None:
        pass

    def sessions(self) -> int:
        """How many Chromium has now."""
        names = [name for name, _ in self.sent]
        return names.count("createBrowserContext") - names.count("disposeBrowserContext")


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.connection = FakeConnection()
        self.chromium = Chromium("none", "none", tabs=12, sessions=3)

    async def visit(self, host: str, during: Any = None) -> None:
        async with self.chromium._tab(self.connection, host):  # type: ignore[arg-type]
            if during:
                await during
        await asyncio.sleep(0.001)  # For what closes in the background.

    def created(self) -> int:
        return [name for name, _ in self.connection.sent].count("createBrowserContext")

    async def test_only_the_latest_sessions_are_kept(self) -> None:
        for host in ("a", "b", "c", "a", "d"):
            await self.visit(host)
        self.assertEqual((self.created(), self.connection.sessions()), (4, 3))
        await self.visit("a")  # It was used after b, so it is still there.
        self.assertEqual(self.created(), 4)
        await self.visit("b")
        self.assertEqual((self.created(), self.connection.sessions()), (5, 3))
        for number in range(500):
            await self.visit(f"{number}")
        self.assertEqual(self.connection.sessions(), 3)
        self.assertEqual((len(self.chromium._sessions), self.chromium._closing), (3, set()))

    async def test_a_session_with_an_open_page_stays(self) -> None:
        done = asyncio.Event()
        slow = [asyncio.create_task(self.visit(f"slow{n}", done.wait())) for n in range(5)]
        for number in range(20):
            await self.visit(f"{number}")
        self.assertEqual(self.created(), 25)
        await self.visit("slow0")
        self.assertEqual(self.created(), 25)
        done.set()
        await asyncio.gather(*slow)
        await self.visit("last")
        self.assertEqual(self.connection.sessions(), 3)

    async def test_pages_of_one_new_website_share_a_session(self) -> None:
        await asyncio.gather(*(self.visit("a") for _ in range(9)))
        self.assertEqual(self.created(), 1)

    async def test_failures_and_cancelled_pages_keep_no_session_open(self) -> None:
        for broken in ("createTarget", "attachToTarget", "closeTarget"):
            self.connection.broken = broken
            with contextlib.suppress(BrowserError):
                await self.visit("a")
        self.connection.broken = ""
        for host in ("a", "b"):
            page = asyncio.create_task(self.visit(host, asyncio.sleep(9)))
            await asyncio.sleep(0.01)
            page.cancel()
            await asyncio.gather(page, return_exceptions=True)
        self.assertEqual({s.tabs for s in self.chromium._sessions.values()}, {0})
        self.connection.broken = "setDownloadBehavior"  # Then it would accept downloads.
        with self.assertRaises(BrowserError):
            await self.visit("new")
        self.assertNotIn("new", self.chromium._sessions)


class TabsTests(unittest.TestCase):
    def test_the_setting(self) -> None:
        self.assertEqual([tabs_from(text) for text in ("", "1", "12")], [4, 1, 12])
        for wrong in ("0", "13", "-1", "many", "1.5", "²"):
            with self.subTest(wrong), self.assertRaises(ValueError):
                tabs_from(wrong)


if __name__ == "__main__":
    unittest.main()
