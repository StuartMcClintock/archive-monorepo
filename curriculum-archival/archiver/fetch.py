"""Retrieve pages and files over HTTP with limits on size, redirects, retries and pace."""
import email.message
import hashlib
import io
import re
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .logs import security_event
from .netguard import BlockedURL, check_url
from .scope import host_matches

MAX_REDIRECTS = 8
MAX_WAIT = 30
KEPT_HEADERS = ("content-type", "content-length", "content-disposition", "last-modified", "etag", "date")


class FetchError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


class _Retry(Exception):
    def __init__(self, error, wait=None):
        self.error, self.wait = error, wait


@dataclass
class Reply:
    url: str
    final_url: str
    status: int
    headers: dict
    bytes: int
    sha256: str
    body: Optional[bytes] = None      # None when the content was written to a file
    redirects: list = field(default_factory=list)

    @property
    def content_type(self):
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    @property
    def text(self):
        charset = re.search(r"charset=[\"']?([\w-]+)", self.headers.get("content-type", ""), re.I)
        for name in filter(None, (charset and charset.group(1), "utf-8")):
            try:
                return self.body.decode(name)
            except (LookupError, UnicodeDecodeError):
                continue
        return self.body.decode("cp1252", "replace")

    @property
    def filename(self):
        message = email.message.Message()
        message["content-disposition"] = self.headers.get("content-disposition", "")
        try:
            name = message.get_filename()
        except (ValueError, LookupError):
            name = None
        return name or unquote(urlsplit(self.final_url).path.rsplit("/", 1)[-1])


class Pacer:
    """Spaces out requests to each host, across all workers."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.clock, self.sleep = clock, sleep
        self.lock, self.next = threading.Lock(), {}

    def wait(self, host, gap):
        with self.lock:
            now = self.clock()
            start = max(now, self.next.get(host, 0))
            self.next[host] = start + gap
        if start > now:
            self.sleep(start - now)


PACER = Pacer()


class Fetcher:
    def __init__(self, network, budget, transport=None, pacer=PACER, sleep=time.sleep):
        self.network, self.budget, self.pacer, self.sleep = network, budget, pacer, sleep
        self.robots = {}
        route = {"transport": transport} if transport else {"proxy": network.proxy_url}
        self.client = httpx.Client(follow_redirects=False, trust_env=False, timeout=network.timeout_seconds, headers={
            "User-Agent": network.user_agent, "Accept-Encoding": "gzip, identity", "Accept-Language": "en-US,en;q=0.8"}, **route)

    def close(self):
        self.client.close()

    def get(self, url, limit, to=None, page_only=False, allow=None, robots=True) -> Reply:
        """Fetch a URL into memory, or into the file `to`. `allow` decides whether each redirect may be followed."""
        try:
            current = check_url(url)
            first, redirects = current, []
            for _ in range(MAX_REDIRECTS + 1):
                if robots:
                    self.check_robots(current)
                reply = self._attempts(current, limit, to, page_only)
                if isinstance(reply, Reply):
                    reply.url, reply.redirects = first, redirects
                    return reply
                redirects.append(current)
                current = check_url(urljoin(current, reply))
                if allow and not allow(current):
                    security_event("redirect_refused", url=first, target=current)
                    raise FetchError("out_of_scope", f"redirects to {urlsplit(current).hostname}, which is not an official or known hosting site")
            raise FetchError("too_many_redirects")
        except BlockedURL as error:
            security_event("url_blocked", url=str(url)[:500], reason=str(error))
            raise FetchError("blocked_url", str(error)) from None

    def _attempts(self, url, limit, to, page_only):
        for attempt in range(self.network_retries + 1):
            self.budget.check()
            host = urlsplit(url).hostname
            rules = self.robots.get(f"{urlsplit(url).scheme}://{urlsplit(url).netloc}")
            asked = (rules.crawl_delay(self.network.robots_agent) if rules else None) or 0
            self.pacer.wait(host, max(self.network.seconds_between_requests, min(asked, 10)))
            try:
                return self._once(url, limit, to, page_only)
            except _Retry as retry:
                if attempt == self.network_retries:
                    raise retry.error from None
                self.budget.spend("total_retries")
                self.sleep(min(MAX_WAIT, retry.wait if retry.wait is not None else 2 ** attempt))

    @property
    def network_retries(self):
        return self.budget.limits.retries_per_request

    def _once(self, url, limit, to, page_only):
        try:
            with self.client.stream("GET", url) as response:
                status = response.status_code
                if status in (301, 302, 303, 307, 308) and response.headers.get("location"):
                    return response.headers["location"]
                if response.headers.get("x-squid-error"):
                    detail = response.headers["x-squid-error"][:100]
                    if detail.startswith("ERR_ACCESS_DENIED"):
                        security_event("proxy_refused", url=url)
                        raise FetchError("blocked_by_proxy", detail)
                    raise _Retry(FetchError("network", detail))
                if status in (429, 500, 502, 503, 504):
                    raise _Retry(FetchError("http_error", f"HTTP {status}"), _seconds(response.headers.get("retry-after")))
                if status in (401, 403):
                    raise FetchError("access_denied", f"HTTP {status}")
                if status in (404, 410):
                    raise FetchError("not_found", f"HTTP {status}")
                if status >= 300:
                    raise FetchError("http_error", f"HTTP {status}")
                kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if page_only and kind and kind not in ("text/html", "application/xhtml+xml", "text/plain", "application/xml", "text/xml"):
                    raise FetchError("not_a_page", kind)
                if (_seconds(response.headers.get("content-length")) or 0) > limit:
                    raise FetchError("too_large", f"over {limit:,} bytes")
                sink = open(to, "wb") if to else io.BytesIO()
                with sink:
                    size, digest = 0, hashlib.sha256()
                    for piece in _decoded(self._counted(response), response.headers.get("content-encoding", "")):
                        size += len(piece)
                        if size > limit:
                            raise FetchError("too_large", f"over {limit:,} bytes")
                        digest.update(piece)
                        sink.write(piece)
                    body = None if to else sink.getvalue()
                headers = {k: response.headers[k][:1000] for k in KEPT_HEADERS if k in response.headers}
                return Reply(url, url, status, headers, size, digest.hexdigest(), body)
        except httpx.TimeoutException:
            raise _Retry(FetchError("timeout")) from None
        except httpx.ProxyError as error:  # the proxy answers a refused HTTPS request this way
            if "403" in str(error):
                security_event("proxy_refused", url=url)
                raise FetchError("blocked_by_proxy", "the egress proxy refused this destination") from None
            raise _Retry(FetchError("network", "proxy error")) from None
        except httpx.TransportError as error:
            raise _Retry(FetchError("network", type(error).__name__)) from None
        except httpx.InvalidURL as error:
            raise FetchError("blocked_url", str(error)) from None
        except zlib.error:
            raise FetchError("bad_encoding", "compressed response is damaged") from None

    def _counted(self, response):
        for chunk in response.iter_raw(65536):
            self.budget.spend("download_bytes", len(chunk))
            yield chunk

    # -------------------------------------------------------------- robots.txt
    def check_robots(self, url):
        rules = self._rules(url)
        if rules is not None and not rules.can_fetch(self.network.robots_agent, url):
            raise FetchError("robots", "the site's robots.txt asks automated tools not to fetch this")

    def sitemaps(self, url):
        rules = self._rules(url)
        return (rules.site_maps() if rules else None) or [f"https://{urlsplit(url).hostname}/sitemap.xml"]

    def _rules(self, url):
        parts = urlsplit(url)
        if not self.network.respect_robots or host_matches(parts.hostname or "", self.network.robots_exempt_hosts):
            return None
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.robots:
            rules = RobotFileParser()
            try:
                rules.parse(self.get(origin + "/robots.txt", 500_000, robots=False).text.splitlines())
            except FetchError as error:
                # A missing file allows everything. If the site cannot answer at all, neither can the page.
                if error.code in ("timeout", "network") or error.detail.startswith("HTTP 5") or error.detail == "HTTP 429":
                    raise FetchError(error.code, f"robots.txt could not be read ({error.detail or error.code})") from None
                rules.allow_all = True
            rules.modified()
            self.robots[origin] = rules
        return self.robots[origin]


def _seconds(text):
    return int(text) if text and re.fullmatch(r"\d{1,15}", text.strip()) else None


def _decoded(chunks, encoding):
    """Decompress in small bounded steps, so a tiny response cannot expand past the size limit in one go."""
    encoding = encoding.strip().lower()
    if encoding in ("", "identity"):
        yield from chunks
        return
    if encoding not in ("gzip", "x-gzip", "deflate"):
        raise FetchError("bad_encoding", encoding[:40])
    inflater = zlib.decompressobj(47)  # accepts both gzip and zlib headers
    for data in chunks:
        while data:
            yield inflater.decompress(data, 65536)
            data = inflater.unconsumed_tail
    yield inflater.flush()
    if not inflater.eof:
        raise FetchError("bad_encoding", "compressed response ended early")
