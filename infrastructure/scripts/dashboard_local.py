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
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import dashboard  # noqa: E402

HERO = '<section class="hero">'
TILES = '<div class="tiles">'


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
        if (data / "wayback/submissions.jsonl").stat().st_size <= shared:
            return page
        links = dashboard.Links(query.get("archive", ""))
    except (OSError, dashboard.Refused):
        return page
    record = dashboard.submissions(data)
    # Keep the instance view if it has moved ahead or our log could not be read.
    count = re.search(r'<section class="hero"><strong>([\d,]+)</strong>', page)
    if not (record.known or record.unknown) or (count and int(count[1].replace(",", "")) > len(record.first)):
        return page
    progress = dashboard.noted_progress(data)
    if path == "/wayback":
        parts = dashboard.wayback_page(record, progress, "./infra wayback run")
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

    def serve(self, path, query):
        if path not in dashboard.PAGES and path not in ("/download", "/style.css"):
            return self.answer(404, "text/plain", b"no such page\n")
        connection = http.client.HTTPConnection("127.0.0.1", self.server.tunnel, timeout=60)
        try:
            # Fixed destination. Never forward browser headers, cookies or an absolute URL.
            connection.request("GET", path + ("?" + urlencode(query) if query else ""))
            with connection.getresponse() as response:
                kind = response.getheader("Content-Type", "application/octet-stream")
                if response.status == 200 and path in ("/", "/wayback"):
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
            self.answer(502, "text/plain", b"Could not reach the dashboard. Check the Session Manager connection.\n")
        finally:
            connection.close()


def server(port, tunnel, data, shared):
    ready = dashboard.Server(socket.create_server(("127.0.0.1", port)), Handler)
    ready.tunnel, ready.data, ready.shared = tunnel, data, shared
    return ready


def main(data, port, fingerprint, command):
    shared = shared_length(data, fingerprint)
    if shared is None:
        print("Using the instance dashboard. This Mac could not verify that it has the full instance record.", flush=True)
        os.execvp(command[0], [*command, f"portNumber=8700,localPortNumber={port}"])
    with server(port, None, data, shared) as ready:
        with socket.create_server(("127.0.0.1", 0)) as temporary:
            ready.tunnel = temporary.getsockname()[1]
        print(f"Wayback saves on this Mac are included at http://localhost:{port}", flush=True)
        threading.Thread(target=ready.serve_forever, daemon=True).start()
        try:
            return subprocess.call([*command, f"portNumber=8700,localPortNumber={ready.tunnel}"])
        finally:
            ready.shutdown()


if __name__ == "__main__":
    try:
        sys.exit(main(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except OSError as problem:
        sys.exit(f"Could not open the dashboard: {problem}")
