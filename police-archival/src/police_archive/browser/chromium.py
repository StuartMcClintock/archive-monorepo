"""Opens one address in Chromium: a page as it looks after its scripts ran, or a file's own bytes.

It never follows a redirect, whether from the server or from a script. The gateway gets the new
address instead, and checks it like any other. An answer other than 200 is final: its scripts do not
run. Forms are never submitted. Chromium's own user agent stays as it is, with this application's
name added, so a website can see that the visitor is automated and who it is.

Chromium reports a body that broke off as complete. Files are therefore requested uncompressed, and
counted against the length that the website declared. Without a declared length nobody notices.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
from collections.abc import AsyncIterator, Coroutine, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urldefrag, urlsplit

from police_archive.browser.cdp import BrowserError, Connection

FLAGS = (
    "--headless=new",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-breakpad",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-domain-reliability",
    "--disable-extensions",
    "--disable-gpu",
    "--disable-quic",
    "--disable-sync",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--proxy-bypass-list=<-loopback>",  # Nothing goes around the proxy, not even loopback.
)
SKIPPED = ("Image", "Media", "Font")
HTML_TYPES = ("text/html", "application/xhtml+xml")
TABS = 4
# Websites that keep their cookies and cache. Each takes megabytes, and a long run sees thousands.
SESSIONS = 40
MAX_RELOADS = 3
MAX_HTML_CHARACTERS = 20_000_000
SETTLE_SECONDS = 8.0
CHUNK_BYTES = 1 << 18
_READ_DOM = (
    "((document.doctype ? '<!DOCTYPE html>' : '') + (document.documentElement?.outerHTML ?? ''))"
    f".slice(0, {MAX_HTML_CHARACTERS})"
)


@dataclass
class Opened:
    status: int
    headers: dict[str, str]  # Lowercase names; the first value wins for duplicates.
    body: AsyncIterator[bytes]
    waited: float  # Seconds until a tab was free. Shows whether the browser keeps up.


@dataclass
class _Answer:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    request: str | None = None  # Set while Chromium holds the body back for us.


@dataclass
class _Session:
    """What one website's pages share."""

    context: str
    tabs: int = 0  # Open now. Only a session without any may be closed.


class Chromium:
    def __init__(
        self, program: str, proxy: str, extra_flags: Sequence[str] = (), tabs: int = TABS,
        sessions: int = SESSIONS,
    ) -> None:
        self._program = program
        self._flags = (*FLAGS, f"--proxy-server={proxy}", *extra_flags)
        self._connection: Connection | None = None
        self._sessions: dict[str, _Session] = {}  # By host, the latest used at the end.
        self._most_sessions = sessions
        self._choosing = asyncio.Lock()
        self._closing: set[asyncio.Task[None]] = set()
        self._user_agent = ""
        self._starting = asyncio.Lock()
        self._tabs = asyncio.Semaphore(tabs)

    async def _running(self) -> Connection:
        """Start Chromium if it is not running, for example after a crash."""
        async with self._starting:
            if self._connection and not self._connection.closed:
                return self._connection
            await self._stop()
            self._connection = connection = await Connection.launch(self._program, self._flags)
            self._user_agent = (await connection.send("Browser.getVersion"))["userAgent"]
            await connection.send("Target.setDiscoverTargets", {"discover": True})
            return connection

    async def _stop(self) -> None:
        connection, self._connection = self._connection, None
        self._sessions.clear()
        if connection:
            await connection.close()

    async def close(self) -> None:
        async with self._starting:
            await self._stop()

    async def check(self) -> str:
        """Run a script in a new tab. This fails if Chromium cannot build its sandbox."""
        connection = await self._running()
        async with self._tab(connection, "") as (_, session, _):
            result = await connection.send(
                "Runtime.evaluate", {"expression": "6 * 7", "returnByValue": True}, session
            )
            if result["result"].get("value") != 42:
                raise BrowserError("browser_failed", "a page could not run a script")
        return self._user_agent

    async def _session(self, connection: Connection, host: str) -> _Session:
        """Cookies are shared by one host's pages, never between hosts, and live in memory only.
        The caller has one more tab in it from now on, and takes it off `tabs` at the end."""
        async with self._choosing:  # Two pages of a new host must not get a session each.
            session = self._sessions.pop(host, None)
            if session is None:
                created = await connection.send(
                    "Target.createBrowserContext", {"disposeOnDetach": True}
                )
                session = _Session(created["browserContextId"])
                await connection.send(
                    "Browser.setDownloadBehavior",
                    {"behavior": "deny", "browserContextId": session.context},
                )
            self._sessions[host] = session
            session.tabs += 1
        self._close_idle(connection)
        return session

    def _close_idle(self, connection: Connection) -> None:
        """Those that were not used for the longest time. Their websites get a new one later."""
        async def dispose(context: str) -> None:
            with contextlib.suppress(BrowserError):
                await connection.send("Target.disposeBrowserContext", {"browserContextId": context})

        surplus = len(self._sessions) - self._most_sessions
        idle = [host for host, session in self._sessions.items() if not session.tabs]
        for host in idle[: max(0, surplus)]:
            # A task of its own, because the page that caused this can be cancelled.
            task = asyncio.create_task(dispose(self._sessions.pop(host).context))
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

    @asynccontextmanager
    async def _tab(
        self, connection: Connection, host: str
    ) -> AsyncIterator[tuple[str, str, float]]:
        loop = asyncio.get_running_loop()
        asked = loop.time()
        async with self._tabs:
            waited = loop.time() - asked
            shared = await self._session(connection, host)
            target = session = ""
            try:
                target = (
                    await connection.send(
                        "Target.createTarget",
                        {"url": "about:blank", "browserContextId": shared.context},
                    )
                )["targetId"]
                session = (
                    await connection.send(
                        "Target.attachToTarget", {"targetId": target, "flatten": True}
                    )
                )["sessionId"]
                yield target, session, waited
            finally:
                connection.forget(session)
                try:
                    if target:
                        with contextlib.suppress(BrowserError):
                            await connection.send("Target.closeTarget", {"targetId": target})
                finally:
                    shared.tabs -= 1

    @asynccontextmanager
    async def open(
        self,
        url: str,
        *,
        name: str,
        render: bool,
        timeout: float,
        conditions: dict[str, str] | None = None,
    ) -> AsyncIterator[Opened]:
        """`timeout` covers everything up to the first byte of the body."""
        connection = await self._running()
        host = urlsplit(url).hostname or ""
        async with self._tab(connection, host) as (target, session, waited):
            visit = _Visit(connection, target, session, url, render, conditions or {})
            try:
                try:
                    async with asyncio.timeout(timeout):
                        answer = await visit.start(f"{self._user_agent} {name}", timeout)
                except TimeoutError as exc:
                    raise BrowserError("timeout", "the website did not answer in time") from exc
                yield Opened(answer.status, answer.headers, visit.body(answer), waited)
            finally:
                await visit.end()


class _Visit:
    """One address in one tab, driven by Chromium's events."""

    def __init__(
        self,
        connection: Connection,
        target: str,
        session: str,
        url: str,
        render: bool,
        conditions: dict[str, str],
    ) -> None:
        self._connection = connection
        self._frame = target  # The main frame has the ID of its target.
        self._session = session
        self._url = url
        self._render = render
        self._extra = conditions | ({} if render else {"Accept-Encoding": "identity"})
        self._answer: asyncio.Future[_Answer] = asyncio.get_running_loop().create_future()
        self._page: _Answer | None = None  # Set once the page itself is loading.
        self._reloads = 0
        self._events: set[str] = set()
        self._changed = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._html = b""

    async def _send(self, method: str, **params: Any) -> dict[str, Any]:
        return await self._connection.send(method, params, self._session)

    def _later(self, work: Coroutine[Any, Any, Any]) -> None:
        async def quietly() -> None:
            with contextlib.suppress(BrowserError):  # Such as a request that has ended already.
                await work

        task = asyncio.create_task(quietly())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def start(self, user_agent: str, timeout: float) -> _Answer:
        self._connection.listen(self._session, self._on_event)
        await asyncio.gather(
            self._send("Page.enable"),
            self._send("Page.setLifecycleEventsEnabled", enabled=True),
            self._send("Network.enable"),
            self._send("Network.setBypassServiceWorker", bypass=True),
            self._send("Network.setCacheDisabled", cacheDisabled=not self._render),
            self._send("Network.setUserAgentOverride", userAgent=user_agent),
            self._send(
                "Fetch.enable",
                patterns=[
                    {"resourceType": "Document", "requestStage": "Request"},
                    {"resourceType": "Document", "requestStage": "Response"},
                    *({"resourceType": kind, "requestStage": "Request"} for kind in SKIPPED),
                ],
            ),
        )
        self._later(self._navigate())
        if self._render:
            self._later(self._when_settled(timeout))
        return await asyncio.shield(self._answer)

    async def _navigate(self) -> None:
        try:
            result = await self._send("Page.navigate", url=self._url)
        except BrowserError as exc:
            self._fail(exc.code, exc.detail)
            return
        if error := result.get("errorText"):
            self._fail("transport_error", str(error))

    def _fail(self, code: str, detail: str) -> None:
        if not self._answer.done():
            self._answer.set_exception(BrowserError(code, detail[:200]))

    def _finish(self, answer: _Answer) -> None:
        if not self._answer.done():
            self._answer.set_result(answer)

    # ------------------------------------------------------------ events
    def _on_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Fetch.requestPaused":
            self._on_paused(params)
        elif method == "Page.lifecycleEvent" and params["frameId"] == self._frame:
            if params["name"] == "init":
                self._events.clear()
            self._events.add(params["name"])
            self._changed.set()
        elif method == "Page.javascriptDialogOpening":
            self._later(self._send("Page.handleJavaScriptDialog", accept=False))
        elif method in ("Inspector.detached", "Inspector.targetCrashed"):
            self._fail("browser_stopped", "the page crashed")

    def _on_paused(self, event: dict[str, Any]) -> None:
        request, wanted = event["requestId"], event["request"]
        is_response = "responseStatusCode" in event or "responseErrorReason" in event
        is_page = event["resourceType"] == "Document" and event.get("frameId") == self._frame
        if is_response:
            if is_page:
                self._on_response(request, event)
            else:
                self._later(self._send("Fetch.continueRequest", requestId=request))
        elif event["resourceType"] in SKIPPED or wanted["method"] != "GET":
            self._refuse(request)
        elif not is_page:
            self._later(self._send("Fetch.continueRequest", requestId=request))
        elif self._page is None:
            headers = [
                {"name": name, "value": value}
                for name, value in (wanted["headers"] | self._extra).items()
            ]
            self._later(self._send("Fetch.continueRequest", requestId=request, headers=headers))
        elif urldefrag(wanted["url"]).url == urldefrag(self._url).url:
            self._reloads += 1
            if self._reloads > MAX_RELOADS:
                self._refuse(request)
            else:
                self._later(self._send("Fetch.continueRequest", requestId=request))
        else:  # A script or a refresh tag leads elsewhere. The gateway decides about that.
            self._refuse(request)
            self._finish(_Answer(302, {"location": wanted["url"]}))

    def _refuse(self, request: str) -> None:
        self._later(
            self._send("Fetch.failRequest", requestId=request, errorReason="BlockedByClient")
        )

    def _on_response(self, request: str, event: dict[str, Any]) -> None:
        if "responseErrorReason" in event:
            if self._page:  # A reload failed, and Chromium shows its own error page.
                self._fail("transport_error", str(event["responseErrorReason"]))
            # Otherwise Page.navigate reports the exact reason.
            self._later(self._send("Fetch.continueRequest", requestId=request))
            return
        headers: dict[str, str] = {}
        for item in event.get("responseHeaders") or []:
            headers.setdefault(item["name"].lower(), item["value"])
        encoding = headers.get("content-encoding", "identity").strip().lower()
        if self._render and encoding not in ("", "identity"):
            # Chromium has decompressed the body, so these describe something else. For a file they
            # stay, and the gateway refuses it: its completeness cannot be checked.
            del headers["content-encoding"]
            headers.pop("content-length", None)
        answer = _Answer(event["responseStatusCode"], headers)
        kind = headers.get("content-type", "").split(";")[0].strip().lower()
        attached = headers.get("content-disposition", "").lower().startswith("attachment")
        if self._render and answer.status == 200 and kind in HTML_TYPES and not attached:
            self._page = answer
            self._events.clear()
            self._later(self._send("Fetch.continueRequest", requestId=request))
            return
        if answer.status == 200:
            answer.request = request
        self._finish(answer)  # Closing the tab ends the request.

    # ------------------------------------------------------------ bodies
    async def _when_settled(self, timeout: float) -> None:
        """Wait until the page is quiet, but use what is there when time runs short."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout - 5, timeout / 2)
        while not (self._page and {"load", "networkIdle"} <= self._events):
            if self._page and "load" in self._events:
                deadline = min(deadline, loop.time() + SETTLE_SECONDS)
            self._changed.clear()
            try:
                async with asyncio.timeout_at(deadline):
                    await self._changed.wait()
            except TimeoutError:
                break
        if self._page is None:
            return  # Nothing arrived. The caller's own timeout reports that.
        try:
            # A separate world, so that the page's scripts cannot change what these names mean.
            world = await self._send("Page.createIsolatedWorld", frameId=self._frame)
            result = await self._send(
                "Runtime.evaluate",
                expression=_READ_DOM,
                contextId=world["executionContextId"],
                returnByValue=True,
            )
            self._html = str(result["result"].get("value", "")).encode("utf-8", "replace")
        except BrowserError as exc:
            self._fail(exc.code, exc.detail)
            return
        headers = self._page.headers | {"content-type": "text/html; charset=utf-8"}
        headers["content-length"] = str(len(self._html))
        self._finish(_Answer(200, headers))

    async def body(self, answer: _Answer) -> AsyncIterator[bytes]:
        if answer.request is None:
            for start in range(0, len(self._html) if answer.status == 200 else 0, CHUNK_BYTES):
                yield self._html[start : start + CHUNK_BYTES]
            return
        stream = (await self._send("Fetch.takeResponseBodyAsStream", requestId=answer.request))[
            "stream"
        ]
        declared = answer.headers.get("content-length", "")
        if "content-encoding" in answer.headers or not (declared.isascii() and declared.isdigit()):
            declared = ""
        total = 0
        while True:
            part = await self._send("IO.read", handle=stream, size=CHUNK_BYTES)
            data = part.get("data", "")
            if data:
                chunk = base64.b64decode(data) if part.get("base64Encoded") else data.encode()
                total += len(chunk)
                yield chunk
            if part.get("eof"):
                break
        if declared and total != int(declared):
            raise BrowserError("transport_error", f"received {total} of {declared} bytes")

    async def end(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._answer.done() and not self._answer.cancelled():
            self._answer.exception()  # Mark it as seen.
