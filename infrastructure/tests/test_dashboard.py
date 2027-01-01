"""Tests of dashboard.py on an invented archive whose names and texts try to break out of the page."""
import hashlib
import html.parser
import http.client
import json
import os
import random
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from .support import INFRASTRUCTURE

import dashboard
import dashboard_local

PULL = "20261224T185746Z-2b85fe26"
EVIL = "<script>alert(1)</script>\"'><img src=x onerror=y>\x1b[31m"


def build(base):
    """An archive with one pull: 24 monthly PDFs, a web page, a scan and a spreadsheet."""
    archive, entries = base / "archive", []

    def add(label, content, kind="pdf", dates=None, texts=(), state="extracted", **more):
        number = len(entries) + 1
        place = f"US/CA/x-pd/{dates[0][:4] if dates else 'unknown-coverage'}"
        paths = []
        for path, data in [(f"{place}/originals/f{number}.{kind}", content), *((f"{place}/extracted/f{number}.{name}", text.encode()) for name, text in texts)]:
            (archive / path).parent.mkdir(parents=True, exist_ok=True)
            (archive / path).write_bytes(data)
            paths.append(path)
        entries.append({
            "department_id": "x-pd", "publishing_agency": "Example Police Department", "source_url": f"https://pd.example/files/{number}", "discovered_on": "https://pd.example/logs",
            "link_label": label, "classification": "calls_for_service_log", "coverage": {"start": dates[0], "end": dates[1]} if dates else None, "date_evidence": label if dates else None,
            "collected_at": "2026-12-24T18:59:00Z", "run_id": PULL, "format": kind, "size": len(content), "sha256": hashlib.sha256(content).hexdigest(), "document_id": f"d{number}", "version": 1,
            "version_id": f"d{number}-v001", "original_path": paths[0], "extracted": [{"path": path, "size": 1} for path in paths[1:]], "scan": {"status": "clean"}, "extraction_status": state, **more})
        with open(archive / place / "manifest.jsonl", "a") as manifest:
            manifest.write(json.dumps(entries[-1]) + "\n")

    for month in range(1, 25):
        year, number = 2025 + (month - 1) // 12, (month - 1) % 12 + 1
        last = 15 if month == 20 else 28 if number == 2 else 30 if number in (4, 6, 9, 11) else 31
        if month != 22:
            add(f"Calls for service {year}-{number:02}", b"%PDF " + bytes([month]) * (90_000 + month * 700), dates=(f"{year}-{number:02}-01", f"{year}-{number:02}-{last}"),
                texts=[("text.txt", f"Call log\n{year}-{number:02}-03 14:20 TRAFFIC STOP Castro St\n")])
    add(EVIL, b"<html>", "html", texts=[("text.txt", EVIL * 3)])
    add("Scanned log", b"%PDF scan" * 900, state="unsupported", extraction_detail="no_text_layer", coverage_certainty="uncertain", coverage_guess={"start": "2026-10-01", "end": "2026-10-31"},
        coverage_clues=["path: " + EVIL], found_through=["Quarter 4", EVIL])
    add("Summary table", b"PK" * 9000, "xlsx", texts=[("sheet-01.csv", f'Date,Type\n2026-01-02,"{EVIL.replace(chr(34), "")}"\n')])
    run = archive / "runs" / PULL
    for name in ("department-results", "logs"):
        (run / name).mkdir(parents=True)
    department = {"status": "completed_with_gaps", "known_gaps": ["pending_domain_approval (host): Live map <javascript:alert(1)>", "2 link(s) that look like wanted records were seen, not collected"], "pending_domains": [], "error": None}
    (run / "summary.json").write_text(json.dumps({"run_id": PULL, "status": "finished", "mode": "backfill", "no_limits": True, "finished_at": "2026-12-24T19:10:00Z", "departments": {"x-pd": department},
                                                  "totals": {"relevant_discovered": 29, "collected": len(entries), "access_denied": 0, "pending_domain_approval": 1}}, indent=2))
    (run / "department-results/x-pd.json").write_text(json.dumps({"resources": [{"status": "pending_domain_approval", "label": "Live map", "source_url": "javascript:alert(1)", "code": "host"}],
                                                                  "pending_domains": [{"host": "map.example", "found_on": "https://pd.example/logs", "reason": EVIL}]}))
    events = [{"at": "2026-12-24T18:57:50Z", "event": "page", "url": "https://pd.example/logs", "count": 90}, {"at": "2026-12-24T18:57:55Z", "event": "decision", "count": 3, "tokens_in": 9000, "tokens_out": 400},
              {"at": "2026-12-24T18:58:00Z", "event": "tool", "tool": "download_document", "target": "L3", "code": "http_403"}, {"at": "2026-12-24T18:59:00Z", "event": "archived", "url": "https://pd.example/files/1", "bytes": 90700}]
    (run / "logs/x-pd.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
    (base / "previous").mkdir()
    (base / "wayback").mkdir()
    lines = [("minutes", "meetings", "sent", "none"), ("minutes", "meetings", "saved", "none"), ("minutes", "meetings", "saved", "20261230000000"), ("agenda", "meetings", "saved", "none"), ("news", "news", "saved", "none"),
             ("old", "news", "saved", "20010101000000"), ("had", "news", "already_there", "20200101000000"), ("late", "newsletters", "try_again", "none"), ("gone", "newsletters", "failed", "none"), (EVIL, EVIL, "saved", "none")]
    (base / "wayback/submissions.jsonl").write_text("".join(json.dumps({
        "at": "2026-12-30T12:00:00Z", "status": state, "url": f"https://pd.example/{name}", "department_id": "x-pd", "category": category, "classification": "meeting_minutes" if category == "meetings" else category,
        "first_copy_before": before, "timestamp": "20261230120000"}) + "\n" for name, category, state, before in lines) + '{"url": "https://pd.exam')
    return entries


class Checker(html.parser.HTMLParser):
    """Collects links, and notices anything active."""

    def __init__(self, page):
        super().__init__()
        self.links, self.active, self.open = [], [], []
        self.feed(page)

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag in ("script", "img", "iframe", "object", "embed", "style", "base") or ("svg" in self.open and tag != "rect") or any(name.startswith("on") or name == "style" for name in attributes):
            self.active.append((tag, attributes))
        if "href" in attributes:
            self.links.append(attributes["href"])
        if tag not in ("meta", "link", "input", "br"):
            self.open.append(tag)

    def handle_endtag(self, tag):
        assert self.open and self.open.pop() == tag, f"unbalanced {tag}"


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.base = Path(folder.name).resolve() / "police"
        cls.base.mkdir()
        cls.entries = build(cls.base)
        for name in ("settings", "deadline", "uptime"):
            (cls.base.parent / name).write_text({"settings": "MAX_RUNTIME_MINUTES=240\nMAX_EXTENDED_RUNTIME_MINUTES=720\nSTOP_GRACE_MINUTES=15\n", "deadline": "", "uptime": "3600.5 1.0"}[name])
        for name, value in {"BASE": cls.base, "SETTINGS": cls.base.parent / "settings", "DEADLINE": cls.base.parent / "deadline", "UPTIME": cls.base.parent / "uptime"}.items():
            patch = mock.patch.object(dashboard, name, value)
            patch.start()
            cls.addClassCleanup(patch.stop)
        listener = socket.create_server(("127.0.0.1", 0))
        cls.port = listener.getsockname()[1]
        # The service may not open sockets, so neither may the server's constructor.
        with mock.patch.object(dashboard.socket, "socket", side_effect=AssertionError):
            cls.server = dashboard.Server(listener)
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def get(self, address, code=200, method="GET", **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, address, headers={"Host": f"localhost:{self.port}", **headers})
        answer = connection.getresponse()
        body = answer.read()
        self.assertEqual(answer.status, code, (address, body[:300]))
        self.headers = answer.headers
        return body

    def page(self, address, code=200):
        return self.get(address, code).decode()

    def test_every_page_that_can_be_reached_is_safe(self):
        """Follows every link, as a person could."""
        waiting, seen = ["/", "/files?q=traffic&inside=1", "/files?month=2026-03"], set()
        while waiting:
            address = waiting.pop()
            if address in seen or not address.startswith("/") or address == "/style.css":
                continue
            seen.add(address)
            if address.startswith("/download"):
                self.get(address)
                self.assertTrue(self.headers["Content-Disposition"].startswith("attachment; "))
                self.assertEqual(self.headers["Content-Type"], "application/octet-stream")
                continue
            text = self.page(address)
            checked = Checker(text)
            self.assertEqual((checked.active, checked.open), ([], []), address)
            self.assertNotIn("\x1b", text)
            self.assertFalse([link for link in checked.links if not re.match(r"/|https://(pd\.example|web\.archive\.org/web/\d{14}/https://pd\.example)/", link)])
            policy = self.headers["Content-Security-Policy"]
            self.assertIn("default-src 'none'", policy)
            self.assertNotIn("script-src", policy)
            waiting += checked.links
        self.assertGreater(len(seen), 60)

    def test_what_the_wayback_machine_did_not_have(self):
        text = self.page("/wayback")
        self.assertIn("<strong>4</strong><span>documents are in the Wayback Machine because of this project", text)

        def cells(name):
            row = re.search(rf"<tr><td class=\"\">(<b>)?{name}(</b>)?</td>.*?</tr>", text)[0]
            return [re.sub("<[^>]+>", "", cell) for cell in row.split("</td>")[:-1]]
        self.assertEqual(cells("meetings"), ["meetings", "2", "0", "0", "0"])   # once new, always counted, and only once
        self.assertEqual(cells("news"), ["news", "1", "1", "1", "0"])
        self.assertEqual(cells("newsletters"), ["newsletters", "0", "0", "0", "2"])
        self.assertEqual(cells("All"), ["All", "4", "1", "1", "2"])
        self.assertEqual(cells("x-pd"), ["x-pd", "4", "1", "1", "2"])
        self.assertIn('href="https://web.archive.org/web/20261230120000/https://pd.example/news"', text)
        self.assertIn('http-equiv="refresh"', text)   # its latest line is new, so it is still running
        overview = self.page("/")
        self.assertIn("<strong>4</strong>", overview)
        self.assertIn('href="/wayback"', overview)
        record = self.base / "wayback/submissions.jsonl"
        self.addCleanup(record.write_text, record.read_text())
        record.unlink()
        self.assertIn("Nothing was submitted yet", self.page("/wayback"))
        self.assertNotIn("because of this project", self.page("/"))

    def test_wayback_volume_counts_each_saved_version_once(self):
        record = self.base / "wayback/submissions.jsonl"
        self.addCleanup(record.write_text, record.read_text())
        first = {"url": "https://pd.example/file", "status": "saved", "first_copy_before": "none", "size": 250_000_000, "sha256": "a" * 64}
        newer = first | {"sha256": "b" * 64, "size": 1_000_000_000, "first_copy_before": "20261230120000"}
        unknown = {"url": "https://pd.example/agenda", "status": "saved", "first_copy_before": "none", "timestamp": "20261231120000"}
        lines = [first, first, newer, newer | {"size": None}, unknown, unknown]
        lines += [first | {"url": first["url"] + status, "status": status} for status in ("sent", "try_again", "already_there", "failed")]
        record.write_text("".join(json.dumps(line) + "\n" for line in lines))
        for path in ("/", "/wayback"):
            text = self.page(path)
            self.assertIn("<strong>2</strong><span>documents", text)
            self.assertIn("<b>1.250 GB</b> across 2 saved versions with known file sizes · 1 more with unknown size", text)
        record.write_text(json.dumps(unknown))
        self.assertIn("No file sizes recorded", self.page("/wayback"))
        record.write_text(json.dumps(newer | {"size": 12345}))
        self.assertIn("&lt;0.001 GB</b> across 1 saved version with known file sizes", self.page("/"))

    def test_wayback_index_reports_limits_and_falls_back_if_behind(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            (base / "wayback").mkdir()
            path = base / "wayback/submissions.jsonl"
            path.touch()
            index = path.with_name("wayback.sqlite3")
            db = sqlite3.connect(index)
            db.executescript("""
                CREATE TABLE checkpoint(bytes);
                INSERT INTO checkpoint VALUES(0);
                CREATE TABLE urls(key,latest,first_save);
                CREATE TABLE versions(size);
                CREATE TABLE events(id INTEGER PRIMARY KEY, at,code,retry_at,scope);
            """)
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            db.executemany("INSERT INTO events(at,code) VALUES(?,?)",
                           [(now, "http_429"), ("2000-01-01T00:00:00Z", "http_429"), (now, EVIL)])
            db.commit()
            db.close()
            record = dashboard.submissions(base)
            text = dashboard.wayback_page(record, ({}, False), "run")[1]
            self.assertIn("Wayback limits and service errors", text)
            self.assertIn('http_429</td>' + '<td class="n">1</td>' * 3 + '<td class="n">2</td>', text)
            self.assertFalse(Checker(text).active)
            path.write_text('{"url":"https://example.org","status":"saved","size":100}\n')
            self.assertEqual(dashboard.submissions(base).saved_bytes, 100)

    def test_the_progress_of_the_wayback_machine_list(self):
        folder = self.base / "wayback"
        record, note = folder / "submissions.jsonl", folder / "progress.json"
        self.addCleanup(record.write_text, record.read_text())
        self.addCleanup(note.unlink, missing_ok=True)

        def iso(ago):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))

        def shown(**more):
            note.write_text(json.dumps({"at": iso(20), "started_at": iso(7200), "state": "submitting", "until": None, "message": None, "total": 1000, "left": 700, "collecting": False} | more, indent=2))
            text = self.page("/status")
            return text[text.index("<h2>Wayback Machine, from AWS"):].split("</section>")[0]
        self.assertIn("Not started", self.page("/status"))   # an older job left no note
        states = [("saved", "none", None)] * 120 + [("already_there", "2020", None)] * 170 + [("failed", "none", 1)] * 6 + [("try_again", "none", 3)] * 4 + [("try_again", "none", 1), ("sent", "none", None)]
        record.write_text("".join(json.dumps({"at": iso(600), "status": state, "url": f"https://pd.example/{n}", "first_copy_before": before, "tries": tries, "timestamp": "20261230120000"}) + "\n" for n, (state, before, tries) in enumerate(states)))
        text = shown()
        for part in ("<b>30.0%</b> of the whole list is done, over all runs: 300 of 1,000", "120 new to", "170 already there", "10 could not be saved", "700 left", 'x="0.000%" y="0" width="12.000%"', 'x="12.000%" y="0" width="17.000%"', 'x="29.000%" y="0" width="1.000%"',
                     "About 5 hours of running at the pace of the last 2 hours (2.5 a minute)"):
            self.assertIn(part, text)
        self.assertNotIn("style=", text)
        self.assertNotIn("can go down", text)
        self.assertIn("can go down", shown(collecting=True))
        self.assertIn("About 8 days of running", shown(left=28_800, total=29_100))
        self.assertIn("shows after an hour", shown(started_at=iso(1800)))
        self.assertIn("<b>99.9%</b>", shown(total=100_000, left=1))   # 100% only when nothing is left
        self.assertIn("30.0% of the list is done", (shown(), self.page("/"))[1])
        self.assertIn('<b>30.0%</b> of the list is done, 700 left. <a href="/status">', self.page("/wayback"))
        waiting = shown(state="waiting", until="2026-12-31T00:05:00Z", message=EVIL)
        self.assertIn(">Waiting</span></p><p>Until 2026-12-31 00:05 UTC", waiting)
        os.utime(record, (1, 1))   # no answer for a long time, but it is running
        self.assertIn('http-equiv="refresh"', self.page("/wayback"))
        self.assertNotIn(EVIL, waiting)
        self.assertNotIn("a minute)", waiting)
        for more, part in (({"at": iso(900)}, "No sign of it for 15 min"), ({"state": "waiting", "at": iso(900)}, "No sign of it for 15 min"), ({"state": "interrupted"}, "Someone stopped it 20 s ago. 700 addresses are left. To go on: sudo"),
                           ({"state": "watching", "left": 0}, "Nothing is left"), ({"state": "complete"}, "To go on"), ({"state": "complete", "left": 0}, ">Finished<"), ({"state": "ended", "message": "no key"}, "ended early 20 s ago: no key")):
            self.assertIn(part, shown(**more))
        self.assertNotIn("To go on", shown(state="complete", left=0))
        for more in ({"total": 0}, {"total": "x"}, {"left": 2000}, {"left": 5, "total": None}):
            self.assertIn("Not started", shown(**more), more)
        note.write_text("[1")
        self.assertIn("Not started", self.page("/status"))
        self.assertNotIn("of the list is done", self.page("/wayback"))

    def test_how_healthy_the_wayback_job_is(self):
        now = time.time()

        def at(ago):
            return datetime.fromtimestamp(now - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def health(*groups, started=7200, held=None):
            """Each group is (status, how many in the last hour)."""
            states = [state for state, count in groups for _ in range(count)]
            last = {str(n): {"status": state, "at": at(3500 * n / len(states)), "code": "bad-gateway"} for n, state in enumerate(states)} | {"old": {"status": "saved", "at": at(5000)}}
            return dashboard.wayback_health(last, {"state": "submitting", "at": at(5), "started_at": at(started), "total": 9, "left": 5, "held": held}, True, "run it")
        held = {"seconds": 2700, "times": 30, "why": "its index refused the connection"}
        recovering = dashboard.wayback_health({}, {"state": "recovering"}, True, "run it")
        self.assertEqual(recovering[1], "Recovering")
        self.assertIn("one new capture per minute", recovering[2])
        self.assertEqual(health(("saved", 240)), ("good", "Working", "4.0 addresses a minute."))
        kind, word, reason = health(("saved", 90), ("sent", 200), held=held)
        self.assertEqual((kind, word), ("warning", "Slow"))
        self.assertEqual(reason, "1.5 addresses a minute, with a target of 3. The Internet Archive held it up for 45 of the last 60 minutes, mostly because its index refused the connection.")
        self.assertEqual(health(("saved", 200), held=held)[1], "Slow")
        self.assertEqual(health(("saved", 200), held=held | {"seconds": 600})[:2], ("good", "Working"))
        self.assertIn("Time asleep", health(("saved", 90))[2])
        self.assertEqual(health(("saved", 100), ("try_again", 101))[1:], ("Needs attention", "101 of the last 201 addresses did not work, mostly: bad gateway."))
        self.assertEqual(health(("saved", 5), ("try_again", 10))[1], "Slow")   # too few to say more
        self.assertEqual(health(("sent", 3), held=held)[:2], ("critical", "Needs attention"))
        self.assertEqual(health(started=600)[1:], ("Working", "It started 10 min ago. Its pace shows after 15 minutes"))
        self.assertEqual(health(("saved", 240), held={"seconds": "x"})[0], "good")
        self.assertEqual(health(("saved", 240), held=[1])[0], "good")

    def test_how_healthy_a_collection_is(self):
        now = time.time()

        def at(ago):
            return datetime.fromtimestamp(now - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def end(reason="finished"):
            return [{"event": "job_finished", "reason": reason, "at": at(9000)}]

        def health(logs, state="running", kind="good"):
            ended = [name for name, events in logs.items() if state != "running" or dashboard.ending(events)]
            return dashboard.collector_health(dashboard.Pull("x", True, {"finished_at": "2026-12-31T06:43:56Z"}, kind, state, logs, list(logs), ended))
        busy, good = {"busy": [{"event": "page", "at": at(30)}]}, {f"d{n}": end() for n in range(6)}
        stalled = {f"s{n}": end("stalled") for n in range(2)}
        self.assertEqual(health(busy | good)[:2], ("good", "Working"))
        self.assertIn("1 department at work, the latest news 30 s ago", health(busy | good)[2])
        for logs, reason in ((busy | good | stalled, "2 of 8 ended departments did not finish, mostly: got stuck"), (busy | {"quiet": [{"event": "page", "at": at(1800)}]}, "No news for 25 minutes from quiet"),
                             ({"busy": [{"event": "llm_error", "at": at(60)}] * 3}, "The model did not answer 3 times")):
            self.assertEqual(health(logs)[:2], ("warning", "Needs attention"))
            self.assertIn(reason, health(logs)[2])
        with mock.patch.object(dashboard.shutil, "disk_usage", return_value=mock.Mock(free=5_000_000_000)):
            self.assertIn("Only 5.0 GB are free", health(busy)[2])
        waits = {"w": [{"event": "paused", "count": 5000, "at": at(60)}], "quiet": [{"event": "page", "at": at(1800)}]}
        self.assertEqual(health(waits)[:2], ("", "Waiting"))
        self.assertEqual(health({})[2], "It is starting or finishing")
        self.assertEqual(health(good, "finished"), ("good", "Finished", "2026-12-31 06:43 UTC. Every department finished"))
        self.assertEqual(health(good | stalled, "finished")[0], "warning")
        self.assertEqual(health(good, "ended without finishing", "warning")[:2], ("critical", "Stopped"))
        self.assertEqual(health(good, "failed", "critical")[1], "Failed")

    def test_the_page_on_this_mac(self):
        program = """
import json, sys, threading, urllib.request
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import show_wayback
server = show_wayback.server(Path(sys.argv[2]), 0)
threading.Thread(target=server.serve_forever, daemon=True).start()
host, port = server.server_address[:2]
print(host)
print(urllib.request.urlopen(f"http://localhost:{port}/wayback").read().decode())
"""
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder).resolve() / "data"
            (data / "wayback").mkdir(parents=True)

            def shown():
                return subprocess.run([sys.executable, "-c", program, str(INFRASTRUCTURE / "scripts"), str(data)], capture_output=True, text=True, check=True, env={"PATH": "", "no_proxy": "*"}).stdout
            text = shown()
            self.assertTrue(text.startswith("127.0.0.1\n"))
            self.assertIn("Nothing was submitted yet: ./infra wayback run", text)
            self.assertNotIn('href="/live"', text)
            (data / "wayback/submissions.jsonl").write_text((self.base / "wayback/submissions.jsonl").read_text())
            self.assertIn("<strong>4</strong>", shown())
            program = program.replace("/wayback\")", "/status\")")
            self.assertIn("Wayback Machine, from this Mac", shown())

    def test_dashboard_with_a_continuing_mac_record(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        data = Path(folder.name)
        record = data / "wayback/submissions.jsonl"
        record.parent.mkdir()
        original = (self.base / "wayback/submissions.jsonl").read_bytes()
        record.write_bytes(original)
        fingerprint = f"{len(original)} {hashlib.sha256(original).hexdigest()}"
        shared = dashboard_local.shared_length(data, fingerprint)
        self.assertEqual(shared, len(original))
        self.assertIsNone(dashboard_local.shared_length(data, "1 " + "0" * 64))
        self.assertIsNone(dashboard_local.shared_length(data, f"{shared + 1} {hashlib.sha256(original).hexdigest()}"))
        self.assertIsNone(dashboard_local.shared_length(data, "unknown"))
        proxy = dashboard_local.server(0, self.port, data, shared)
        threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        download = self.get("/download?id=d3-v001")
        self.port = proxy.server_address[1]
        self.assertIn("<strong>4</strong>", self.page("/wayback"))
        note = record.with_name("progress.json")
        note.write_text(json.dumps({"total": 100, "left": 90, "state": "submitting", "at": datetime.now(timezone.utc).isoformat()}))

        def save(name):
            with record.open("a") as stream:
                stream.write("\n" + json.dumps({"url": f"https://pd.example/{name}", "status": "saved", "first_copy_before": "none",
                                               "classification": "complaint_record", "category": "complaints", "at": "2026-12-31T12:00:00Z",
                                               "timestamp": "20261230120000", "size": 100_000_000 if name != "agenda" else None}) + "\n")
        save("agenda")   # Same address as on the instance.
        save("mac")
        for path in ("/", "/wayback"):
            text = self.page(path)
            self.assertEqual(text.count('class="hero"'), 1)
            self.assertIn("<strong>5</strong><span>documents", text)
            self.assertIn("<b>0.100 GB</b>", text)
            self.assertIn("10.0%", text)
            self.assertIn("default-src 'none'", self.headers["Content-Security-Policy"])
            self.assertFalse(Checker(text).active)
        self.assertIn("complaint record", text)
        self.assertIn('http-equiv="refresh"', text)
        self.assertIn('href="/files"', text)
        text = self.page("/status")
        self.assertEqual(text.count('class="job'), 2)
        for part in ("Collector, on AWS", ">Finished<", "1 of 1 department", "Wayback Machine, from this Mac", "10.0%", 'href="/live"', 'http-equiv="refresh"'):
            self.assertIn(part, text)
        self.assertEqual(Checker(text).active, [])
        both = self.base / "wayback/progress.json"   # A job on AWS at the same time must not go unnoticed.
        self.addCleanup(both.unlink, missing_ok=True)
        both.write_text(note.read_text())
        self.assertIn("Wayback Machine, from AWS", self.page("/status"))
        both.unlink()
        with mock.patch.dict(dashboard.PAGES):
            del dashboard.PAGES["/status"]   # the instance before its update, as the Mac's own list has it
            older = self.server
            with mock.patch.object(dashboard_local.dashboard, "PAGES", dict(dashboard.PAGES, **{"/status": None})), mock.patch.object(older, "RequestHandlerClass", type("Old", (dashboard.Handler,), {
                    "serve": lambda handler, path, query: handler.answer(404, "text/plain", b"no such page")})):
                text = self.page("/status")
        self.assertIn("AWS still has an older dashboard", text)
        self.assertIn("Wayback Machine, from this Mac", text)
        tunnel, proxy.tunnel = proxy.tunnel, 1   # nothing listens there
        text = self.page("/status")
        self.assertIn("The connection to AWS ended", text)
        self.assertEqual(text.count("Collector, on AWS"), 1)   # An old card looked like now.
        self.assertRegex(text, r"Before that, \d+ s ago: Finished, 1 of 1 department ended\.")
        self.assertNotIn(">Finished<", text)
        self.assertTrue(proxy.wanted.is_set())
        proxy.tunnel, proxy.off = None, ("", "Off", "The instance is stopped")
        for path in ("/", "/status"):
            self.assertIn(">Off<", self.page(path))
        self.assertIn("<strong>5</strong>", self.page("/wayback"))
        self.assertIn("./infra start", self.page("/live", 503))
        self.get("/style.css")
        self.get("/x", 404)
        proxy.tunnel, proxy.shared = tunnel, None   # The record does not fit, but the job on this Mac is still its own.
        self.assertIn("<strong>4</strong>", self.page("/wayback"))
        self.assertIn("Wayback Machine, from this Mac", self.page("/status"))
        proxy.shared = shared
        save("another")
        self.assertIn("<strong>6</strong>", self.page("/"))
        self.assertIn("<b>0.200 GB</b>", self.page("/wayback"))
        self.assertNotIn('http-equiv="refresh"', self.page("/wayback?still=1"))
        self.assertEqual(self.get("/download?id=d3-v001"), download)
        self.assertIn("attachment", self.headers["Content-Disposition"])
        self.assertEqual(self.get("/", method="HEAD"), b"")
        self.get("/", 403, Host="other.example")
        self.get("/wayback", 501, method="POST")
        self.get("/?archive=../archive", 404)
        self.get("/style.css")
        record.unlink()
        self.assertIn("<strong>4</strong>", self.page("/wayback"))
        self.assertEqual((self.base / "wayback/submissions.jsonl").read_bytes(), original)

    def test_the_page_on_this_mac_connects_again(self):
        data = self.base / "mac"
        data.mkdir()
        proxy = dashboard_local.server(0, self.port, data, None)
        self.addCleanup(proxy.server_close)
        proxy.seen = time.time() - 60, dashboard.job(dashboard.COLLECTOR, ("good", "Working", "x"), "<p><b>3 of 9 departments</b> ended</p>")
        calls, tried = [], threading.Semaphore(0)
        answers = ["(TargetNotConnected) i-0 is not connected.", "Your session has expired. Please reauthenticate using 'aws login'.", "something else"]

        def run(command, **options):
            calls.append((command, proxy.tunnel))
            return subprocess.CompletedProcess(command, 254, None, answers[len(calls) - 1])

        class Over(Exception):
            pass

        def pause(seconds):
            self.assertEqual(seconds, dashboard_local.RETRY_SECONDS)
            self.assertIsNone(proxy.tunnel)
            tried.release()
            if len(calls) == len(answers):
                raise Over

        def loop():
            with self.assertRaises(Over):
                dashboard_local.reconnect(proxy, ["aws", "--profile", "mine", "start"])

        with mock.patch.object(dashboard_local.subprocess, "run", run), mock.patch.object(dashboard_local.time, "sleep", pause):
            thread = threading.Thread(target=loop, daemon=True)
            thread.start()
            self.assertFalse(tried.acquire(timeout=0.2))   # Nobody looks, so nothing is tried.
            self.assertEqual(calls, [])
            for part in ("The instance is off, or still starting", "aws login --profile mine", "The connection to AWS ended"):
                proxy.wanted.set()
                self.assertTrue(tried.acquire(timeout=5))
                self.assertIn(part, proxy.off[2])
                self.assertEqual(proxy.off[1], "Not connected")
            thread.join(5)
        self.assertEqual([tunnel for _, tunnel in calls], [self.port] * 3)   # Used while the command runs.
        self.assertEqual(dashboard_local.before(proxy.seen), '<p class="soft">Before that, 60 s ago: Working, 3 of 9 departments ended.</p>')

        # Connected again: the page shows AWS, and an earlier reason is forgotten.
        proxy.tunnel, proxy.off = self.port, ("warning", "Not connected", "old")
        threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(proxy.shutdown)
        self.port, mine = proxy.server_address[1], self.port
        self.addCleanup(setattr, self, "port", mine)
        self.assertNotIn("Not connected", self.page("/status"))
        self.assertEqual(proxy.off, dashboard_local.LOST)

    def test_what_a_person_should_look_at(self):
        text = self.page(f"/pull?id={PULL}")
        for expected in ("1 file is a web page, not a document", "1 file has no readable text", "2 link(s) that look like wanted records", "map.example", "9,400", "Agent downloaded a file: http 403", "finished"):
            self.assertIn(expected, text)
        self.assertIn("August 2026: 15 of 31 days, 1 file", text)
        self.assertNotIn("pending_domain_approval (host)", text)   # it is in the table of what was not saved
        self.assertNotIn("October 2026", text)   # nothing covers it, so the month is empty

    def test_minutes_do_not_hide_gaps_in_the_call_logs(self):
        manifest = self.base / "archive/US/CA/x-pd/2026/manifest.jsonl"
        before = manifest.read_text()
        self.addCleanup(manifest.write_text, before)
        entry = json.loads(before.splitlines()[0]) | {"version_id": "m1-v001", "format": "html", "classification": "meeting_minutes", "coverage": {"start": "2026-10-27", "end": "2026-10-27"}}
        manifest.write_text(before + json.dumps(entry) + "\n")
        for address in ("/", f"/pull?id={PULL}"):
            text = self.page(address)
            self.assertIn("meeting minutes</a>", text)
            self.assertIn("2026-10-27 to 2026-10-27", text)
            self.assertNotIn("October 2026", text)
        self.assertIn("1 file is a web page, not a document", text)   # the log, not the minutes
        self.assertIn("1 file</p>", self.page("/files?kind=meeting_minutes"))
        models = (Path(__file__).parents[2] / "police-archival/src/police_archive/models.py").read_text()
        for name in dashboard.LOGS:
            self.assertIn(f'"{name}"', models)

    def test_how_certain_a_period_is(self):
        scan = self.entries[-2]["version_id"]
        text = self.page(f"/file?id={scan}")
        for expected in ("perhaps 2026-10-01 to 2026-10-31", "uncertain", "path: &lt;script&gt;", "Quarter 4 &lsaquo; &lt;script&gt;"):
            self.assertIn(expected, text)
        self.assertIn("1 file has an uncertain period", self.page(f"/pull?id={PULL}"))
        self.assertIn(scan, self.page("/files?certainty=uncertain"))
        self.assertNotIn(scan, self.page("/files?month=2026-10"))   # a guess does not count

    def test_filters_and_search(self):
        def count(address):
            return int(re.search(r"<p>(\d+) files?", self.page(address))[1])
        self.assertEqual(count("/files"), len(self.entries))
        self.assertEqual(count("/files?year=2026"), 11)
        self.assertEqual(count("/files?month=2026-08"), 1)
        self.assertEqual(count("/files?type=xlsx"), 1)
        self.assertEqual(count("/files?text=unsupported"), 1)
        self.assertEqual(count("/files?q=castro"), 0)
        self.assertEqual(count("/files?q=CASTRO+st&inside=1"), 23)
        self.assertEqual(count("/files?q=nowhere&inside=1"), 0)
        for odd in ("month=0000-01", "month=2026-13", "page=99999", "path=x&target=y", "year=abcd", "q=%00%ff"):
            self.page(f"/files?{odd}")

    def test_a_file(self):
        text = self.page("/file?id=d3-v001&q=traffic")
        self.assertIn("<mark>TRAFFIC</mark>", text)
        self.assertIn("the stored file is unchanged", text)
        body = self.get("/download?id=d3-v001")
        self.assertEqual(hashlib.sha256(body).hexdigest(), self.entries[2]["sha256"])
        self.assertIn("<td>Date</td><td>Type</td>", self.page(f"/file?id={self.entries[-1]['version_id']}"))

    def test_time_and_space(self):
        text = self.page("/")
        self.assertIn("2 h 59 min", text)
        self.assertIn("for archives", text)

    def test_only_this_computer_and_only_reading(self):
        self.get("/", 403, Host="evil.example")
        self.get("/", 403, Host=f"localhost.evil.example:{self.port}")
        self.get("/", Host="127.0.0.1:9000")
        for method in ("POST", "PUT", "DELETE"):
            self.get("/", 501, method=method)
        source = (INFRASTRUCTURE / "host/dashboard.py").read_text()
        self.assertNotRegex(source, r"subprocess|os\.system|write_text|write_bytes|unlink|rmtree|rename|\bexec\(|\beval\(")

    def test_wrong_addresses(self):
        for address in ("/x", "/file", "/file?id=../../x", "/pull?id=..", "/pull?id=20200101T000000Z-00000000", "/?archive=../archive", "/?archive=20200101T000000Z", "/download?id=x", "/../etc/passwd"):
            self.get(address, 404)

    def test_links_out_of_the_archive_are_refused(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve() / "police"
        base.mkdir()
        (base.parent / "secret").write_text("TOP SECRET")
        entries = build(base)
        for relative in (entries[0]["original_path"], entries[0]["extracted"][0]["path"]):
            (base / "archive" / relative).unlink()
            os.symlink(base.parent / "secret", base / "archive" / relative)
        with mock.patch.object(dashboard, "BASE", base):
            text = self.page("/file?id=d1-v001")
            self.assertIn("The original is missing", text)
            self.assertNotIn("TOP SECRET", text)
            self.assertNotIn(b"TOP SECRET", self.get("/download?id=d1-v001", 404))
            self.assertNotIn("TOP SECRET", self.page("/files?q=top+secret&inside=1").split("</form>")[1])

    def test_changed_files_are_noticed(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve() / "police"
        base.mkdir()
        entries = build(base)
        (base / "archive" / entries[0]["original_path"]).write_bytes(b"other")
        with mock.patch.object(dashboard, "BASE", base):
            self.assertIn("THE STORED FILE DIFFERS", self.page("/file?id=d1-v001"))

    def test_a_running_pull_updates_itself_and_other_archives_can_be_opened(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve() / "police"
        base.mkdir()
        build(base)
        summary = base / "archive/runs" / PULL / "summary.json"
        summary.write_text('{"status": "running"}')
        with mock.patch.object(dashboard, "BASE", base):
            self.assertIn('http-equiv="refresh"', self.page(f"/pull?id={PULL}"))
            for path in summary.parent.rglob("*"):
                os.utime(path, (1, 1))
            text = self.page(f"/pull?id={PULL}")
            self.assertIn("ended without finishing", text)
            self.assertNotIn("http-equiv", text)
            (base / "previous/20261224T185746Z").mkdir()
            (base / "archive").rename(base / "previous/20261224T185746Z/archive")
            self.page("/", 404)
            (base / "archive").mkdir()
            self.assertIn("/?archive=20261224T185746Z", self.page("/"))
            text = self.page("/files?archive=20261224T185746Z")
            self.assertIn("set aside as 20261224T185746Z", text)
            links = [unquote(link) for link in Checker(text).links if link.startswith("/file?")]
            self.assertTrue(links and all("archive=20261224T185746Z" in link for link in links))

    def test_what_each_department_is_doing_now(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve() / "police"
        base.mkdir()
        build(base)
        archive, now = base / "archive", time.time()
        run = archive / "runs" / "20261230T070331Z-4cdd47a3"
        (run / "logs").mkdir(parents=True)

        def at(ago):
            return datetime.fromtimestamp(now - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def log(department, *events, queue=None, known=False):
            (run / "logs" / f"{department}.jsonl").write_text("".join(json.dumps({"at": at(ago), "event": event, **more}) + "\n" for ago, event, more in events) + "[1]\nbroken")
            place = archive / "US/CA" / department
            place.mkdir(parents=True, exist_ok=True)
            if queue is not None:
                (place / "queue.json").write_text(json.dumps({"files": [{}] * queue}))
            if known:
                (place / "memory.json").write_text("{}")

        def phase(ago, name):
            return ago, "phase", {"phase": name}

        def row(text, department):
            return re.sub(r"<[^>]+>", "|", re.search(rf"<tr><td[^>]*><a [^>]*>{department}</a></td>.*?</tr>", text)[0])

        spent = {"count": 2, "tokens_in": 1000, "tokens_out": 234}
        log("exploring", (3000, "decision", spent), phase(65, "decide"), (61, "decision", spent), phase(60, "act"), queue=7)
        log("loading", phase(300, "decide"), phase(200, "download"), (200, "queue", {"count": 5}), (100, "download", {"code": "collected"}), (90, "archived", {"url": "https://pd.example/a.pdf", "bytes": 5}), queue=99)
        log("reopening", phase(30, "seed"), (20, "page", {"url": "javascript:alert(1)", "count": 3}), known=True)
        log("opening", phase(30, "seed"))
        log("silent", phase(900, "decide"))
        log("strange", (5, "phase", {"phase": EVIL}), (4, "decision", {"tokens_in": "many", "tokens_out": -5}), (3, "paused", {"count": 10 ** 30}))
        log("done", (4000, "job_started", {}), (400, "job_finished", {"reason": "time_limit"}), queue=3)
        names = ["exploring", "loading", "reopening", "opening", "silent", "strange", "done", "later-pd", EVIL]
        (run / "summary.json").write_text(json.dumps({"status": "running", "departments_requested": names}))
        with mock.patch.object(dashboard, "BASE", base):
            with mock.patch.object(dashboard, "span", side_effect=AssertionError):   # It must not read all manifests.
                text = self.page("/live")
            self.assertEqual(Checker(text).active, [])
            self.assertIn('http-equiv="refresh"', text)
            for part in ("1 of 9", "Not started yet: 2", "later-pd", "<strong>2,468</strong>", "<strong>1,234</strong>"):
                self.assertIn(part, text)
            for department, parts in {"exploring": ("Exploring: opening", "yes", "|7|", "2,468", "1 min ago"), "loading": ("Downloading its queue", "|no|", "|4|", "Saved a file"), "reopening": ("Reopening pages", "|no|"),
                                      "opening": ("Opening its starting pages",), "silent": ("Exploring", "15 min ago"), "strange": ("Starting",), "done": ("reached its time limit", "|3|", "1 h 0 min")}.items():
                for part in parts:
                    self.assertIn(part, row(text, department))
            self.assertLess(text.index(">exploring</a>"), text.index(">loading</a>"))

            # While it waits for the plan limit, nothing is written. That is not the end of the run.
            log("exploring", phase(4000, "decide"), (4000, "paused", {"count": 9000}), queue=0)
            for path in run.rglob("*"):
                os.utime(path, (1, 1))
            for address in ("/live", f"/pull?id={run.name}"):
                self.assertIn('http-equiv="refresh"', self.page(address))
            self.assertIn("Waiting for the plan limit to reset, until", row(self.page("/live"), "exploring"))
            log("exploring", phase(9000, "decide"), (9000, "paused", {"count": 60}))
            (run / "logs/strange.jsonl").unlink()   # Its last event is a wait, a moment ago.
            for path in run.rglob("*"):
                os.utime(path, (1, 1))
            text = self.page("/live")
            self.assertNotIn("http-equiv", text)
            self.assertIn("cut off", row(text, "exploring"))
            self.assertIn("Never started: 3", text)

    def test_how_long_a_pull_still_takes(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve() / "police"
        base.mkdir()
        build(base)
        now = time.time()

        def at(ago):
            return datetime.fromtimestamp(now - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def pull(name, status, logs, **more):
            run = base / "archive/runs" / name
            (run / "logs").mkdir(parents=True, exist_ok=True)
            (run / "summary.json").write_text(json.dumps({"status": status, "mode": "backfill", "workers": 2, "exploring_minutes": 120} | more))
            for department, events in logs.items():
                (run / "logs" / f"{department}.jsonl").write_text("".join(json.dumps({"at": at(ago), "event": event} | extra) + "\n" for ago, event, extra in events))

        def ended(ago, minutes, reason="finished"):
            return [(ago + 60 * minutes, "job_started", {}), (ago, "job_finished", {"reason": reason})]

        def phase(ago, name):
            return ago, "phase", {"phase": name}

        def left():
            text = self.page("/status")
            return re.sub(r"<[^>]+>", "", text[text.index("<h2>Collector"):].split("</section>")[0])

        def still(department):
            row = re.search(rf"<tr><td[^>]*><a [^>]*>{department}</a></td>.*?</tr>", self.page("/live"))[0]
            return re.sub(r"<[^>]+>", "|", row)
        now_running = {
            "early": [phase(4800, "download"), phase(1800, "seed"), (60, "decision", {})], "first": [phase(1200, "download"), (1200, "queue", {"count": 60}), *((1200 - 30 * n, "download", {}) for n in range(1, 40))],
            "last": [phase(6000, "decide"), phase(900, "second_look"), phase(600, "download"), (600, "queue", {"count": 40}), *((600 - 30 * n, "download", {}) for n in range(1, 21))],
            "slow": [phase(9000, "decide"), (5400, "paused", {"count": 3600}), (60, "decision", {})], "new": [phase(50, "download"), (50, "queue", {"count": 9}), (10, "download", {})],
            "over": [phase(9000, "decide"), phase(1200, "second_look")], "done": ended(60, 30), "stopping": [phase(900, "download"), (2, "stop", {"reason": "finished"})]}
        names = [*now_running, "later"]
        with mock.patch.object(dashboard, "BASE", base), mock.patch.dict(dashboard.LENGTHS, clear=True):
            pull("20261230T070331Z-4cdd47a3", "running", now_running, departments_requested=names, started_at=at(9000))
            text = left()
            for part in ("1 of 9 departments ended. Time so far: 2 h 30 min", "7 working now", "1 not started", "shows once 10 departments have ended"):
                self.assertIn(part, text)
            self.assertNotIn("Roughly", text)
            for department, words in {"early": "|at most 1.5 hours of exploring|", "first": "|about 10 min for its queue, then at most 2 hours of exploring|", "last": "|about 10 min for its queue|", "slow": "|at most 30 min of exploring|",
                                      "new": "|its queue, then at most 2 hours of exploring|", "over": "|nearly done exploring|", "stopping": "|almost nothing|"}.items():
                self.assertIn(words, still(department))   # The wait of the slow one does not count.

            # Each took an hour, so nothing is uncertain. Failed ones and another mode say nothing.
            pull("20261229T070331Z-4cdd47a3", "finished", {f"d{n}": ended(90_000, 60) for n in range(12)} | {f"e{n}": ended(90_000, 1, "llm_error") for n in range(12)})
            pull("20261228T070331Z-4cdd47a3", "finished", {f"d{n}": ended(190_000, 600) for n in range(12)}, mode="incremental")
            running = {"one": [phase(1800, "decide"), (5, "decision", {})], "two": [phase(1200, "decide")]}
            pull("20261230T080331Z-4cdd47a3", "running", running, departments_requested=["one", "two", "three", "four"], started_at=at(1800))
            text = left()
            self.assertIn("Roughly 1.5 hours left", text)   # 30 and 40 minutes, then an hour for each of the others
            self.assertNotIn("too early", text)
            self.assertIn("Working", text)
            (base.parent / "uptime").write_text("13500 1.0")   # of four hours
            with mock.patch.object(dashboard, "UPTIME", base.parent / "uptime"):
                self.assertIn("Needs attentionThe instance stops in 15 min, which may be too early", left())
                self.assertEqual(left().count("The instance stops"), 1)
            running["two"] = [phase(1300, "decide"), (1200, "paused", {"count": 4800})]
            pull("20261230T080331Z-4cdd47a3", "running", running, departments_requested=["one", "two", "three", "four"], started_at=at(1800))
            text = left()
            self.assertIn("Waiting for the plan limit to reset, until", text)
            self.assertRegex(text, r"Roughly ([\d.]+ to )?[\d.]+ hours? left after that")

            pull("20261230T080331Z-4cdd47a3", "finished", {name: ended(600, 20) for name in ("one", "two", "three", "four")}, departments_requested=["one", "two", "three", "four"], started_at=at(4200), finished_at=at(600))
            text = left()
            self.assertIn("4 of 4 departments ended. Time taken: 1 h 0 min", text)
            self.assertIn("Finished", text)
            self.assertIn('<b>4 of 4 departments</b> ended. <a href="/status">', self.page("/live"))
            self.assertIn("12 of 12 departments</b> ended", self.page("/live?pull=20261228T070331Z-4cdd47a3"))   # an earlier one keeps its bar
            self.assertNotIn("Roughly", text)

    def test_the_range_of_time_left_holds(self):
        """Pulls are invented from how long real departments took. The end has to be in the range in most of them."""
        minutes = [180] + [120] * 18 + [111, 104, 76, 56, 56, 54, 54, 52, 46, 37, 33, 32, 26, 26, 17, 16, 15, 14, 13, 10, 9, 5, 5, 4, 1]
        chance, inside, shorter = random.Random(7), 0, 0
        for number in range(60):
            free, times = [0] * 8, []
            for _ in range(50):
                begin = min(free)
                times.append((begin, begin + 60 * chance.choice(minutes)))
                free[free.index(begin)] = times[-1][1]
            now = max(free) * (0.3, 0.5, 0.7)[number % 3]
            found = dashboard.time_range([b - a for a, b in times if b <= now] + [60 * value for value in minutes], [(now - a, 0, 0) for a, b in times if a <= now < b], sum(a > now for a, _ in times), 8)
            inside += found[0] * 0.9 <= max(free) - now <= found[1] * 1.1
            shorter += max(free) - now < found[0] * 0.9
        self.assertGreaterEqual(inside, 45)
        self.assertLessEqual(shorter, 12)
        self.assertIsNone(dashboard.time_range([60] * 9, [], 5, 8))
        self.assertEqual(dashboard.time_range([60] * 10, [(50, 700, None)], 0, 8), (700, 700))   # Only its queue is left.
        self.assertEqual(dashboard.time_range([60] * 10, [(50, 700, 0)], 0, 8), (700, 700))   # The queue takes longer than what is usual.
        low, high = dashboard.time_range([60] * 10, [(50, 7000, 7200)], 0, 8)   # Exploring goes on after the queue.
        self.assertTrue(7700 < low < 9000 and 12_500 < high < 14_200, (low, high))
        self.assertGreater(dashboard.time_range([60] * 10, [(500, 0, 0)], 0, 8)[1], 0)   # Longer than any before.
        # One that is aside keeps no worker busy, so the five others begin at once.
        self.assertEqual(dashboard.time_range([60] * 10, [(50, 700, None)], 5, 1, aside=1), (700, 700))
        self.assertEqual(dashboard.time_range([60] * 10, [(50, 700, None)], 5, 1), (1000, 1000))
        # Those that run for long already show that the short ones are not typical, only first.
        self.assertEqual(dashboard.likely([10, 30], [20, 20]), [(10, 0.25), (30, 0.75)])
        self.assertGreater(dashboard.time_range([60] * 20 + [600], [(120, 0, 0)] * 30, 3, 30)[0], 1000)

    def test_departments_that_stepped_aside(self):
        now = time.time()

        def log(*names, ago=5):
            return [{"at": datetime.fromtimestamp(now - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "event": name} for name in names]

        self.assertEqual([dashboard.is_aside(log(*names)) for names in (
            (), ("phase",), ("stepped_aside", "download"), ("stepped_aside", "waits_for_slot"), ("stepped_aside", "waits_for_slot", "has_slot", "phase"))], [False, False, True, True, False])
        logs = {"a": log("phase"), "b": log("stepped_aside", "download"), "c": log("stepped_aside", "waits_for_slot", ago=7200)}
        pull = dashboard.Pull(PULL, True, {}, "", "running", logs, ["a", "b", "c", "d"], [])
        with mock.patch.object(dashboard, "LOW_SPACE", 0):
            self.assertEqual(dashboard.collector_health(pull)[:2], ("good", "Working"))   # Waiting its turn is not being stuck.
            self.assertIn("3 departments at work (2 of them only with slow files)", dashboard.collector_health(pull)[2])
            logs["b"] = log("stepped_aside", "download", ago=7200)
            self.assertIn("No news for 25 minutes from b", dashboard.collector_health(pull)[2])
        # The time left counts them, last in the list, but not among the workers.
        logs = {"b": log("stepped_aside", "download", ago=900), "a": log("phase", ago=60)}
        with mock.patch.object(dashboard, "lengths_for", return_value=[]), mock.patch.object(dashboard, "time_range", return_value=None) as asked:
            dashboard.progress_of(None, PULL, {"workers": 8}, logs, ["a", "b", "c"], [], True)
        _, active, waiting, workers, aside = asked.call_args[0]
        self.assertEqual(([round(age, -1) for age, _, _ in active], waiting, workers, aside), ([60, 900], 1, 8, 1))

    def test_which_earlier_departments_count(self):
        def events(minutes, *more):
            return [{"at": "2026-12-30T10:00:00Z", "event": "job_started"}, *more, {"at": f"2026-12-30T10:{minutes}:00Z", "event": "job_finished", "reason": "finished"}]
        self.assertEqual(dashboard.length_of(events(30, {"event": "paused", "count": 600})), 1200)
        self.assertIsNone(dashboard.length_of(events(30)[:1]))
        archive = mock.Mock(root=self.base / "archive", logs=lambda name: {"old": events(50)}, summary=lambda name: {"mode": "backfill"})
        with mock.patch.dict(dashboard.LENGTHS, clear=True):
            self.assertEqual(dashboard.lengths_for(archive, "20261231T000000Z-00000000", "backfill", {"a": events(10)}), [600, 3000])
            self.assertEqual(dashboard.lengths_for(archive, "20261231T000000Z-00000000", "backfill", {n: events(10) for n in range(15)}), [600] * 15)   # Enough of its own.

    def test_a_pull_of_thousands_of_departments(self):
        """Logs of ended departments are shortened and remembered. The pages have to show the same as with all of their events."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve() / "police"
        run, long_ago = base / "archive/runs" / PULL, time.time() - 7200

        def at(seconds):
            return f"{datetime.fromtimestamp(long_ago + seconds, timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
        (run / "logs").mkdir(parents=True)
        names = [f"town-{number:03}" for number in range(260)]
        (run / "summary.json").write_text(json.dumps({"status": "running", "departments_requested": names + [f"later-{number}" for number in range(250)]}))
        for number, name in enumerate(names):
            events = [{"at": at(0), "event": "job_started"}]
            for turn in range(6):
                events += [{"at": at(200 * turn + 10), "event": "decision", "tokens_in": 1000 + number, "tokens_out": 10}, {"at": at(200 * turn + 20), "event": "archived", "version_id": "x"},
                           {"at": at(200 * turn + 20), "event": "page", "url": "https://town.example/"}, {"at": at(200 * turn + 30), "event": "phase", "phase": "decide"},
                           {"at": at(200 * turn + 40), "event": "resource", "status": "access_denied", "code": "http_403", "url": "https://town.example/same"}]
            events += [{"at": at(1250), "event": "paused", "count": 60}, {"at": at(1400 + number), "event": "job_finished", "reason": "finished"}]
            path = run / "logs" / f"{name}.jsonl"
            path.write_text("".join(json.dumps(event) + "\n" for event in events[:-1] if number == 7) or "".join(json.dumps(event) + "\n" for event in events))
            os.utime(path, (long_ago + 1400 + number,) * 2)
            place = base / "archive/US/CA" / name
            place.mkdir(parents=True)
            (place / "queue.json").write_text(json.dumps({"files": [{}] * number}))
        views, short = ("/live", "/live?view=pace", "/live?view=problems", "/status"), {}
        with mock.patch.object(dashboard, "BASE", base), mock.patch.object(dashboard, "SHORT", short), mock.patch.object(dashboard.time, "time", return_value=long_ago + 7200), mock.patch.object(dashboard, "host_tiles", list):
            with mock.patch.object(dashboard, "SHORTEN_MINUTES", 10_000):
                whole = [self.page(view) for view in views]
            self.assertEqual(short, {})
            self.assertEqual([self.page(view) for view in views], whole)
            self.assertEqual(len(short), 259, "one did not end, so nothing of it is left out")
            self.assertLess(max(len(events) for _, events in short.values()), 20)
            with mock.patch.object(dashboard, "_objects", side_effect=AssertionError) as read:   # Only the log of the one that did not end is read again.
                with self.assertRaises(AssertionError):
                    dashboard.Archive().logs(PULL)
                self.assertEqual(read.call_count, 1)
            self.assertIn("The newest 200 of 259", whole[0])
            self.assertIn(">259</td>", whole[0])
            self.assertNotIn("town-050<", whole[0])
            self.assertIn("later-199 and 50 more", whole[0])
            self.assertIn(f"{6 * sum(1010 + number for number in range(260)):,}", whole[0])
            changed = run / "logs/town-003.jsonl"
            changed.write_text(changed.read_text().replace('"tokens_in": 1003', '"tokens_in": 9003'))
            os.utime(changed, (long_ago, long_ago))
            self.assertIn(f"{6 * sum(1010 + number for number in range(260)) + 48_000:,}", self.page("/live"))

    def test_more_files_than_fit_into_memory(self):
        pages = ("/", "/files", f"/pull?id={PULL}")
        entry = dashboard.Archive().entries[0]
        with mock.patch.object(dashboard, "MANIFEST_BYTES", 10), mock.patch.object(dashboard, "PULL_BYTES", 10):
            self.assertIn("too many files to show them all", self.page("/"))
            self.assertIn("Latest pulls", self.page("/"))
            self.assertIn("too many files", self.page("/files", 404))
            self.assertIn("too large for one page", self.page(f"/pull?id={PULL}", 404))
            file = self.page(f"/file?id={entry['version_id']}")
            self.page("/file?id=unknown", 404)
        self.assertEqual(file, self.page(f"/file?id={entry['version_id']}"))
        for page in pages:
            self.assertNotIn("too many files", self.page(page))

    def test_how_one_agent_works(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve() / "police"
        base.mkdir()
        build(base)
        run, place, site = base / "archive/runs" / PULL, base / "archive/US/CA/x-pd", "https://pd.example/"
        (run / "summary.json").write_text('{"status": "running"}')
        events = [
            ("phase", {"phase": "seed"}), ("page", {"url": site, "count": 4}), ("phase", {"phase": "decide"}), ("decision", {"count": 3, "tokens_in": 5000, "tokens_out": 100}), ("phase", {"phase": "act"}),
            ("noted", {"count": 7}), ("skipped", {"url": site + "form.pdf", "reason": "not_a_record"}), ("skipped", {"url": "javascript:alert(1)", "reason": EVIL}), ("tool", {"tool": "skip_links", "code": "2 skipped:not_a_record"}),
            ("tool", {"tool": "download_series", "code": "8 queued, 2 access_denied:robots_disallowed"}), ("tool", {"tool": "download_document", "code": "queued"}),
            *[("resource", {"url": f"{site}no{number}.pdf", "status": "access_denied", "code": "robots_disallowed"}) for number in range(5)], ("tool_refused", {"code": "invalid arguments: summary"}),
            ("phase", {"phase": "decide"}), ("llm_error", {"category": "timeout"}), ("decision", {"tokens_in": 70, "tokens_out": 7}), ("phase", {"phase": "act"}), ("tool", {"tool": "finish_collection", "code": "finished"}),
            ("phase", {"phase": "download"}), ("queue", {"count": 3}), ("archived", {"url": site + "files/1", "bytes": 9, "version_id": "d1-v001"}), ("download", {"code": "collected:new_document"})]
        start = int(time.time()) - 100
        (run / "logs/x-pd.jsonl").write_text("".join(json.dumps({"at": datetime.fromtimestamp(start + number * 3, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "event": event, **more}) + "\n"
                                                     for number, (event, more) in enumerate(events)))
        (place / "queue.json").write_text(json.dumps({"files": [{"url": site + "a.pdf", "label": EVIL, "classification": "meeting_minutes", "day": "2026-01-02"}, 7]}))
        (place / "left-out.json").write_text(json.dumps({"files": {"a": {"url": site + "b.pdf", "label": "Agenda", "why": "its_meeting_has_minutes"}, "b": None, "c": {"url": site + "c.pdf", "label": EVIL, "why": "address_only", "classification": "news_release"}}}))
        (place / "sources.json").write_text(json.dumps({"pending_domains": {"files.example": {"example_url": "https://files.example/x", "reason": EVIL}}}))
        address = f"/department?pull={PULL}&id=x-pd"
        with mock.patch.object(dashboard, "BASE", base):
            pages = {}
            for view in ("steps", "queue", "skipped", "problems", "saved"):
                pages[view] = self.page(f"{address}&view={view}")
                self.assertEqual(Checker(pages[view]).active, [])
                self.assertIn('http-equiv="refresh"', pages[view])
            for view, parts in {
                "steps": ("Turn 1 of the model · chose 9 files, noted the address of 7 files, skipped 2 links (1 not a record", "6 problems · 5,100 tokens, 3 s to answer", "Turn 2 of the model · 1 problem · 77 tokens, 6 s", "Downloading its queue", "saved 1 file", "Opening its starting pages", "read 1 page"),
                "queue": ("meeting minutes", "2026-01-02", "a.pdf"), "skipped": ("not a record", "form.pdf", "its meeting has minutes", "Left out by your rules: 1", "Only the address is noted, for the Wayback Machine: 1", "news release", "c.pdf"),
                "problems": ("refused by the site (robots disallowed)", "no4.pdf", "not possible: invalid arguments: summary", "did not answer: timeout", "files.example"), "saved": ("Calls for service 2025-01",)}.items():
                for part in parts:
                    self.assertIn(part, pages[view])
            self.assertNotIn("no0.pdf", pages["problems"])   # Only the newest examples.
            self.assertNotIn("Calls for service 2025-02", pages["saved"])

            with open(run / "logs/x-pd.jsonl", "a") as log:
                log.write(json.dumps({"at": "2026-12-30T07:00:00Z", "event": "phase", "phase": "decide"}))
            self.assertIn("Waiting for the model · nothing new", self.page(address))
            text = self.page(address + "&still=1")
            self.assertNotIn("http-equiv", text)
            self.assertTrue(all("still=1" in link for link in Checker(text).links if "view=queue" in link))
            self.assertIn("refused by the site", self.page("/live?view=problems"))
            row = re.search(r"<tr><td class=\"d\">\d\d-\d\d \d\d:\d0.*?</tr>", self.page("/live?view=pace"))[0]
            self.assertRegex(re.sub("<[^>]+>+", "|", row), r"\|[\d,]+\|")
            for wrong in (f"/department?pull={PULL}&id=../x-pd", f"/department?pull={PULL}", "/department?id=x-pd", "/live?pull=../runs"):
                self.page(wrong, 404)
            for name in ("queue.json", "left-out.json", "sources.json"):
                for damaged in ("{", "[]", '{"files": 5, "pending_domains": 5}'):
                    (place / name).write_text(damaged)
                    for view in pages:
                        self.page(f"{address}&view={view}")


if __name__ == "__main__":
    unittest.main()
