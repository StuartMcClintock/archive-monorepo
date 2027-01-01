"""Show this Mac's continuation of the instance's Wayback record in ./infra dashboard.

Only the browser-facing port reads the local record. Session Manager still carries ordinary
dashboard GETs on a separate loopback port. Neither record is written or sent to the other host.
"""
import hashlib
import http.client
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import dashboard  # noqa: E402

HERO = '<section class="hero">'
TILES = '<div class="tiles">'
START = "./infra wayback run"
WORKED_SECONDS = 30
RETRY_SECONDS = 20
LOST = ("", "Not connected", "The connection to AWS ended. This page keeps trying to connect again while it is open. What runs on the instance goes on without it.")
WHY = (   # What the AWS command says when it cannot connect.
    (r"TargetNotConnected", ("", "Not connected", "The instance is off, or still starting. With --then-stop, it turns itself off after the last collection, so this can be normal. To check: ./infra status")),
    (r"(?i)expired|credentials|AccessDenied|aws login", ("warning", "Not connected", "AWS wants a new sign-in, which says nothing about the collection. Sign out of the AWS console in your browser. Then: "
                                                         "aws logout --profile {profile}, aws login --profile {profile}. After that, this page connects by itself")),
)
OLDER = ("", "Unknown", "AWS still has an older dashboard, without this page. Once no collection is running: ./infra update police")


def section(page, title):
    """One job of the instance's status page, or nothing."""
    match = re.search(rf'<section class="job[^"]*"><h2>{re.escape(title)}</h2>.*?</section>', page, re.S)
    return match[0] if match else ""


def before(seen):
    """One line about the collector before the connection ended. Not its card, which would look like now."""
    when, card = seen
    words = [re.sub(r"<[^>]*>", "", match[0]) for match in (re.search(r'<p class="health">.*?</p>', card, re.S), re.search(r"<b>[^<]* departments?</b> ended", card)) if match]
    return f'<p class="soft">Before that, {dashboard.pace_of(time.time() - when)} ago: {", ".join(words)}.</p>'


def reason(said, command):
    """Why there is no connection, from what the AWS command printed."""
    profile = command[command.index("--profile") + 1] if "--profile" in command[:-1] else "<name>"
    for pattern, (kind, word, text) in WHY:
        if re.search(pattern, said):
            return kind, word, text.format(profile=profile)
    return LOST


def shared_length(data, fingerprint):
    """The job has one writer and the log only grows. Check the shared bytes once at connection time."""
    match = re.fullmatch(r"(\d{1,12}) ([0-9a-f]{64})", fingerprint)
    if not match:
        return None
    length = int(match[1])
    path = data / "wayback/submissions.jsonl"
    if not path.is_file() or not path.resolve().is_relative_to(data.resolve()):
        return None
    with path.open("rb") as record:
        if os.fstat(record.fileno()).st_size < length:
            return None
        if hashlib.sha256(record.read(length)).hexdigest() == match[2]:
            return length
    return None


def with_wayback(page, path, query, data, shared):
    """Replace just the overview's Wayback section, or render the full Wayback page locally."""
    try:
        size = (data / "wayback/submissions.jsonl").stat().st_size
        # A session refusal can be the only new information since the shared record.
        if size < shared or (size == shared and not (data / "wayback/wayback.sqlite3").is_file()):
            return page
        links = dashboard.Links(query.get("archive", ""))
    except (OSError, dashboard.Refused):
        return page
    record = dashboard.submissions(data)
    # Keep the instance view if it has moved ahead or our log could not be read.
    count = re.search(r'<section class="hero"><strong>([\d,]+)</strong>', page)
    if not (record.known or record.unknown or record.limits) or (count and int(count[1].replace(",", "")) > len(record.first)):
        return page
    progress = dashboard.noted_progress(data)
    if path == "/wayback":
        parts = dashboard.wayback_page(record, progress, START)
        return dashboard.layout(path, query, links, *parts)
    before, marker, after = page.partition(HERO)
    if marker:
        _, end, after = after.partition("</section>")
        if not end:
            return page
    else:   # An instance with no first saves has no Wayback section yet.
        before, marker, after = page.partition(TILES)
        if not marker:
            return page
        after = marker + after
    return before + dashboard.overview_wayback(links, record, progress[0]) + after


class Handler(dashboard.Handler):
    """Inherit the dashboard's Host check, GET/HEAD only, and response security headers."""

    def status(self, query, collector, other=""):
        """The jobs of both computers. This Mac reads its own files, and knows of AWS only what the instance says."""
        data = self.server.data
        mine = dashboard.wayback_job(dashboard.submissions(data), dashboard.noted_progress(data), START, "this Mac")
        page = dashboard.layout("/status", query, dashboard.Links(), "Status", collector + mine + other, True)
        self.answer(200, "text/html; charset=utf-8", page.encode())

    def without_aws(self, path, query):
        if path == "/style.css":
            return self.answer(200, "text/css", dashboard.CSS.encode())
        self.server.wanted.set()
        if path in ("/", "/status"):
            seen = self.server.seen
            return self.status(query, dashboard.job(dashboard.COLLECTOR, self.server.off, before(seen) if seen else ""))
        links = dashboard.Links()
        if path == "/wayback":
            code, parts = 200, dashboard.wayback_page(dashboard.submissions(self.server.data), dashboard.noted_progress(self.server.data), START)
        else:
            code, parts = 503, ("Not available", "<section><p>This page is on AWS, and there is no connection to it now. Start the instance if it is off, and then "
                                                 "open the dashboard again: ./infra start, ./infra dashboard</p></section>", False)
        self.answer(code, "text/html; charset=utf-8", dashboard.layout(path, query, links, *parts).encode())

    def serve(self, path, query):
        if path not in dashboard.PAGES and path not in ("/download", "/style.css"):
            return self.answer(404, "text/plain", b"no such page\n")
        if self.server.tunnel is None:
            return self.without_aws(path, query)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.tunnel, timeout=60)
        try:
            # Fixed destination. Never forward browser headers, cookies or an absolute URL.
            connection.request("GET", path + ("?" + urlencode(query) if query else ""))
            with connection.getresponse() as response:
                if self.server.off[1] == LOST[1]:
                    self.server.off = LOST   # It works, so an earlier reason is over.
                kind = response.getheader("Content-Type", "application/octet-stream")
                if path == "/status":
                    page = response.read().decode("utf-8", "replace")
                    collector = section(page, dashboard.COLLECTOR)
                    if collector:
                        self.server.seen = time.time(), collector
                    # Only one place may submit. If a job runs on AWS too, it has to be seen.
                    other = section(page, dashboard.WAYBACK.format("AWS"))
                    return self.status(query, collector or dashboard.job(dashboard.COLLECTOR, OLDER, '<p><a href="/live">What it is doing now</a></p>'),
                                       other if 'class="job on"' in other else "")
                if response.status == 200 and path in ("/", "/wayback") and self.server.shared is not None:
                    page = response.read().decode("utf-8", "replace")
                    page = with_wayback(page, path, query, self.server.data, self.server.shared)
                    return self.answer(200, kind, page.encode())
                extra = {}
                if path == "/download" and response.getheader("Content-Disposition"):
                    extra["Content-Disposition"] = response.getheader("Content-Disposition")
                self.head(response.status, kind, response.length, **extra)
                if self.command != "HEAD":
                    shutil.copyfileobj(response, self.wfile, 1 << 18)
        except (OSError, http.client.HTTPException):
            if path == "/status":
                return self.without_aws(path, query)
            self.answer(502, "text/plain", b"Could not reach the dashboard. Check the Session Manager connection.\n")
        finally:
            connection.close()


def server(port, tunnel, data, shared):
    ready = dashboard.Server(socket.create_server(("127.0.0.1", port)), Handler)
    ready.tunnel, ready.data, ready.shared = tunnel, data, shared
    ready.off, ready.seen = LOST, None   # Why there is no connection, and (when, what) was last seen of the collector.
    ready.wanted = threading.Event()   # Somebody looks at the page while there is no connection.
    return ready


def only_this_mac():
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        return 0


def reconnect(ready, command):
    """Connect again whenever somebody looks at the page, but not for a page that nobody has open."""
    tunnel = ready.tunnel
    while True:
        ready.tunnel = None
        ready.wanted.clear()
        ready.wanted.wait()
        ready.tunnel = tunnel
        began = time.monotonic()
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
        ready.off = reason(done.stderr, command) if time.monotonic() - began < WORKED_SECONDS else LOST
        ready.tunnel = None
        time.sleep(RETRY_SECONDS)


def main(data, port, fingerprint, command):
    if fingerprint == "off":
        with server(port, None, data, None) as ready:
            ready.off = "", "Off", f"The instance is {command[0]}, so no collection is running, and only its storage costs money. To turn it on: ./infra start"
            threading.Thread(target=ready.serve_forever, daemon=True).start()
            return only_this_mac()
    shared = shared_length(data, fingerprint)
    with server(port, None, data, shared) as ready:
        with socket.create_server(("127.0.0.1", 0)) as temporary:
            ready.tunnel = temporary.getsockname()[1]
        if shared is None:
            print("The overview and the Wayback page show the instance alone. This Mac could not verify that it has the full instance record.", flush=True)
        else:
            print(f"Wayback saves on this Mac are included at http://localhost:{port}", flush=True)
        threading.Thread(target=ready.serve_forever, daemon=True).start()
        began = time.monotonic()
        try:
            command = [*command, f"portNumber=8700,localPortNumber={ready.tunnel}"]
            code = subprocess.call(command)
            if time.monotonic() - began < WORKED_SECONDS:
                return code   # It never worked.
            print(f"The connection to AWS ended. http://localhost:{port}/status connects again when you look at it. Ctrl+C ends the page", flush=True)
            return reconnect(ready, command)
        finally:
            ready.shutdown()


if __name__ == "__main__":
    try:
        sys.exit(main(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except OSError as problem:
        sys.exit(f"Could not open the dashboard: {problem}")
