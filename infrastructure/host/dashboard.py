"""A view-only website for the police archive, opened with ./infra dashboard. It changes nothing and starts no program.

archival-dashboard.service runs it without rights, without a network, and with a read-only view of the police folder only. Names, labels and
text come from websites and are not trusted: everything is escaped, no page has scripts, and originals are only ever sent as downloads.
"""
import calendar
import csv
import hashlib
import heapq
import html
import io
import json
import random
import re
import shutil
import socket
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timezone
from functools import cached_property
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
from pathlib import Path
from socketserver import BaseServer
from typing import NamedTuple
from urllib.parse import parse_qs, quote, urlencode, urlsplit

sys.path.insert(0, "/usr/local/lib/archival")
from archive_data import PULL, TAG, _objects, _read, measure, pulls  # noqa: E402
from host_core import Refused, current_limit, parse_settings, printable  # noqa: E402

BASE = Path("/srv/archival/police")
SETTINGS, DEADLINE, UPTIME = Path("/etc/archival/host.env"), Path("/run/archival/deadline"), Path("/proc/uptime")
ROWS = 200                      # files per page
MANIFEST_BYTES = PULL_BYTES = 70 << 20   # Read, they take about five times as much of the 512 MiB that this service may use.
LOGS = {"calls_for_service_log", "dispatch_log", "cad_records", "calls_for_service_dataset", "combined_incident_call_log", "incident_log", "citation_log"}   # the police application's "calls"
PREVIEW = 200_000               # characters of text per page
SEARCH_BYTES = 300_000_000      # of extracted text read for one search
QUIET_MINUTES = 10              # a pull without news for this long has probably ended without finishing
STUCK_MINUTES = 25              # one large scan can take 20 minutes, so a department may be silent for that long
LOW_SPACE = 10_000_000_000      # bytes for archives
SLOW_PACE = 2.0                 # addresses per minute outside session recovery
START_WAYBACK = "sudo archival wayback police -- --live"   # ./infra wayback show has another one
CSS = """
:root{color-scheme:light;--page:#f6f6f5;--card:#fff;--ink:#191919;--soft:#666;--line:#e2e2e0;--link:#1b64be;--full:#2370cd;--on-full:#fff;--part:#b6d5f8;--on-part:#191919;
--good:#0aac23;--warning:#fbb315;--critical:#dc3c3d;--mark:#ffe9a8}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--page:#111;--card:#191919;--ink:#efefef;--soft:#9c9c9c;--line:#333;--link:#84b9f3;--full:#6aabf1;--on-full:#111;--part:#1757ac;
--on-part:#fff;--mark:#6b5200}}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 system-ui,sans-serif}
header{background:var(--card);border-bottom:1px solid var(--line)}header>div,main{max-width:1180px;margin:auto;padding:12px 20px}
header nav{display:flex;gap:18px;align-items:baseline;flex-wrap:wrap}header b{margin-right:8px}nav a[aria-current]{color:var(--ink);font-weight:600;text-decoration:none}
a{color:var(--link)}h1{font-size:22px;margin:14px 0 4px}h2{font-size:16px;margin:0 0 10px}p{margin:6px 0}.soft{color:var(--soft)}
section{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px;margin:14px 0;overflow-x:auto}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:14px 0}.tiles div{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 16px}
.hero{text-align:center;padding:30px 16px}.hero strong{display:block;font-size:76px;line-height:1.1;font-weight:650;color:var(--full);font-variant-numeric:tabular-nums}.hero span{font-size:18px}
.bar{display:block;width:100%;height:18px;border-radius:4px;background:var(--line);margin:10px 0}.bar .new{fill:var(--full)}.bar .had{fill:var(--part)}.bar .not{fill:var(--critical)}
.key .new{background:var(--full)}.key .had{background:var(--part)}.key .not{background:var(--critical)}
.tiles span{display:block;color:var(--soft);font-size:13px}.tiles strong{font-size:22px;font-weight:600}
table{border-collapse:collapse;width:100%;min-width:760px}th,td{text-align:left;padding:7px 12px 7px 0;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--soft);font-weight:500;font-size:13px}
tr:last-child td{border-bottom:0}.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.d{white-space:nowrap}td{overflow-wrap:anywhere}
.months{width:auto;min-width:0;border-spacing:2px;border-collapse:separate}.months th,.months td{border:0;padding:0;width:52px;height:30px;text-align:center;vertical-align:middle}.months th:first-child{text-align:left}
.months td{border-radius:4px;box-shadow:inset 0 0 0 1px var(--line);color:var(--soft)}.months a{display:block;line-height:30px;color:inherit;text-decoration:none}
.months .full,.key .full{background:var(--full);color:var(--on-full);box-shadow:none}.months .part,.key .part{background:var(--part);color:var(--on-part);box-shadow:none}
.key i{display:inline-block;width:14px;height:14px;border-radius:3px;box-shadow:inset 0 0 0 1px var(--line);vertical-align:-2px;margin:0 6px 0 14px}.key i:first-child{margin-left:0}
.s::before{content:"";display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:7px;background:var(--soft)}.good::before{background:var(--good)}
.warning::before{background:var(--warning);border-radius:2px;transform:rotate(45deg)}.critical::before{background:var(--critical);border-radius:0}
form{display:flex;gap:10px;flex-wrap:wrap;align-items:end}label{font-size:13px;color:var(--soft)}label select,label input[type=search]{display:block;margin-top:3px}
input,select,button{font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:6px 9px}input[type=search]{width:280px;max-width:80vw}
button,.button{background:var(--full);color:var(--on-full);border:0;border-radius:6px;padding:8px 14px;text-decoration:none;display:inline-block;cursor:pointer}
pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:0;font:13px/1.5 ui-monospace,monospace}mark{background:var(--mark);color:inherit}ul{margin:6px 0;padding-left:20px}
.job .health{font-size:19px;font-weight:600;margin:0 0 4px}
.tabs{display:flex;gap:18px;flex-wrap:wrap;margin:18px 0 0}details{border-top:1px solid var(--line);padding:8px 0}summary{cursor:pointer}details li{margin:4px 0;overflow-wrap:anywhere}
dl{display:grid;grid-template-columns:max-content 1fr;gap:6px 18px;margin:0}dt{color:var(--soft)}dd{margin:0;overflow-wrap:anywhere}:focus-visible{outline:2px solid var(--link);outline-offset:2px}
"""
TEXT_STATUS = {"extracted": ("good", "readable"), "native_machine_readable": ("good", "readable"), "unsupported": ("warning", "no text found"), "failed": ("critical", "could not be read")}
OUTCOMES = {"collected": "saved", "unchanged": "already saved", "quarantined": "quarantined", "failed": "failed", "unsupported": "unsupported", "access_denied": "refused by the site",
            "unavailable": "no longer there", "pending_domain_approval": "waiting for your approval of a site"}
# What a department is doing in each phase of the collector, and whether that uses the model.
PHASES = {"revisit": ("Checking its record pages for changes", False), "seed": ("Opening its starting pages", False), "decide": ("Exploring: the model is choosing the next step", True),
          "act": ("Exploring: opening what the model chose", True), "second_look": ("Looking again at links it skipped before", False), "download": ("Downloading its queue", False)}
ENDS = {"finished": ("good", "finished"), "time_limit": ("warning", "reached its time limit"), "timeout": ("warning", "reached its time limit"), "step_budget": ("warning", "reached its step limit"),
        "token_budget": ("warning", "reached its token limit"), "stalled": ("warning", "got stuck"), "department_storage_limit": ("warning", "reached its storage limit"),
        "archive_storage_limit": ("critical", "the archive is full"), "no_accessible_source": ("warning", "no page could be opened"), "llm_error": ("critical", "the model was not available"),
        "internal_error": ("critical", "failed")}


# ---------------------------------------------------------------- text
def esc(value):
    return html.escape(printable("" if value is None else str(value)))


def size(count):
    count = count if isinstance(count, (int, float)) else 0
    for unit in ("bytes", "KB", "MB"):
        if count < 1000:
            return f"{count:.0f} {unit}" if unit == "bytes" or count >= 10 else f"{count:.1f} {unit}"
        count /= 1000
    return f"{count:.1f} GB"


def when(text):
    match = re.match(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d)", str(text))
    return f"{match[1]} {match[2]} UTC" if match else esc(text)


def pull_time(name):
    match = re.match(r"(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)", str(name))
    return "{}-{}-{} {}:{} UTC".format(*match.groups()) if match else esc(name)


def moment(value):
    """Seconds since 1970 of a time in a log, or 0."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0


def whole(value):
    return value if type(value) is int and 0 <= value < 10 ** 12 else 0


def lasting(seconds):
    minutes = max(0, int(seconds)) // 60
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def plural(count, word):
    return f"{count} {word}" + ("" if count == 1 else "s")


def status(kind, text):
    return f'<span class="s {kind}">{esc(text)}</span>'


def table(heads, rows, empty="Nothing here yet."):
    """`heads` ending in "#" are numbers, and in "|" are not wrapped. Cells are HTML."""
    if not rows:
        return f'<p class="soft">{empty}</p>'
    kinds = ["n" if head.endswith("#") else "d" if head.endswith("|") else "" for head in heads]
    top = "".join(f'<th class="{kind}">{head.rstrip("#|")}</th>' for kind, head in zip(kinds, heads))
    return f"<table><tr>{top}</tr>" + "".join("<tr>" + "".join(f'<td class="{kind}">{cell}</td>' for kind, cell in zip(kinds, row)) + "</tr>" for row in rows) + "</table>"


def day(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def span(entry):
    """The period that a file covers, or nothing."""
    coverage = entry.get("coverage")
    if isinstance(coverage, dict):
        start, end = day(coverage.get("start")), day(coverage.get("end"))
        if start and end and start <= end and (end - start).days < 3700:
            return start, end
    return None


CERTAINTY = {"confirmed": "good", "likely": "good", "uncertain": "warning", "unknown": "warning"}


def certainty(entry):
    """How sure the period is. Records from before this was judged have none."""
    level = entry.get("coverage_certainty")
    return level if level in CERTAINTY else "not judged" if span(entry) else "unknown"


def period(entry):
    level = certainty(entry)
    dates = span({"coverage": entry.get("coverage_guess")} if level == "uncertain" else entry)
    if not dates:
        return "unknown"
    shown = str(dates[0]) if dates[0] == dates[1] else f"{dates[0]} to {dates[1]}"
    return status("warning", f"perhaps {shown}") if level == "uncertain" else shown


def clues(entry):
    """What the period was read from, as a list."""
    found = [clue for clue in entry.get("coverage_clues") or [] if isinstance(clue, str)][:10] or [entry.get("date_evidence") or "–"]
    return "<br>".join(esc(clue) for clue in found)


# ---------------------------------------------------------------- archive
class Links:
    """The Wayback record is shared by all archives. Keep the selected archive in its navigation."""

    def __init__(self, tag=""):
        if tag and not re.fullmatch(TAG, tag):
            raise Refused("no such archive")
        self.tag = tag

    def link(self, path, **query):
        query = {key: value for key, value in {"archive": self.tag, **query}.items() if value}
        return html.escape(path + ("?" + urlencode(query) if query else ""))


class Archive(Links):
    """The current police archive, or one that was set aside."""

    def __init__(self, tag=""):
        super().__init__(tag)
        self.root = BASE / "previous" / tag / "archive" if tag else BASE / "archive"
        if not self.root.is_dir():
            raise Refused("no such archive")

    @cached_property
    def entries(self):
        """Read only when a page needs them: they are many megabytes, and the live page is built every 10 seconds."""
        if self.is_large:
            raise Refused("there are too many files to list them all here. The files of one department are under Live, department, Saved files")
        found = [entry for path in sorted(self.root.glob("US/*/*/*/manifest.jsonl")) for entry in _objects(_read(path, self.root))]
        return sorted(found, key=lambda entry: (span(entry) or (date.max, date.max), str(entry.get("link_label"))))

    @cached_property
    def is_large(self):
        """Whether all manifests together would fill the memory of this service."""
        return sum(path.stat().st_size for path in self.root.glob("US/*/*/*/manifest.jsonl")) > MANIFEST_BYTES

    @cached_property
    def folders(self):
        """The folders of each department. Looked up once for a page, because there are thousands."""
        found = {}
        for path in sorted(self.root.glob("US/*/*")):
            found.setdefault(path.name, []).append(path)
        return found

    def file(self, relative):
        """A path inside this archive. Links that lead out of it are refused."""
        try:
            path = (self.root / str(relative)).resolve(strict=True)
        except (OSError, ValueError):
            raise Refused("the file is missing from the archive") from None
        if not path.is_relative_to(self.root.resolve()) or not path.is_file():
            raise Refused("the file is missing from the archive")
        return path

    def _holding(self, version):
        """The entries among which this version is, without keeping those of every department."""
        if not self.is_large:
            return self.entries
        return (entry for path in self.root.glob("US/*/*/*/manifest.jsonl") if version in (text := _read(path, self.root)) for entry in _objects(text))

    def entry(self, version):
        for entry in self._holding(version):
            if entry.get("version_id") == version:
                return entry
        raise Refused("no such file")

    def texts(self, entry):
        """(name, path) of everything readable: what was extracted, or the original if it is plain text already."""
        found = [str(item.get("path")) for item in entry.get("extracted") or [] if isinstance(item, dict)]
        if not found and entry.get("extraction_status") == "native_machine_readable":
            found = [str(entry.get("original_path"))]
        return [(path.rsplit("/", 1)[-1], path) for path in found]

    def _load(self, path):
        try:
            value = json.loads(_read(path, self.root))
        except ValueError:
            value = None
        return value if isinstance(value, dict) else {}

    def summary(self, name):
        if not re.fullmatch(PULL, name) or not (self.root / "runs" / name).is_dir():
            raise Refused("no such pull")
        return self._load(self.root / "runs" / name / "summary.json")

    def pull(self, name):
        """(summary, results, events) with everything in them, which is a lot for a pull of many departments."""
        summary, folder = self.summary(name), self.root / "runs" / name
        if sum(path.stat().st_size for part in ("logs", "department-results") for path in (folder / part).glob("*.json*")) > PULL_BYTES:
            raise Refused("this pull is too large for one page. Its departments are under Live")
        results = [self._load(path) for path in sorted((folder / "department-results").glob("*.json"))]
        events = [(path.stem, event) for path in sorted((folder / "logs").glob("*.jsonl")) for event in _objects(_read(path, self.root)) if event.get("event") != "phase"]
        return summary, results, sorted(events, key=lambda item: str(item[1].get("at")))

    def state(self, name, summary):
        """(kind, text) for a pull."""
        if summary.get("status") == "finished":
            failed = [item for item in (summary.get("departments") or {}).values() if isinstance(item, dict) and item.get("status") == "failed"]
            return ("critical", "failed") if failed else ("good", "finished")
        try:
            folder = self.root / "runs" / name
            latest = max(path.stat().st_mtime for pattern in ("*", "logs/*") for path in folder.glob(pattern))
        except (OSError, ValueError):
            latest = 0
        if time.time() - latest < QUIET_MINUTES * 60:
            return "good", "running"
        # While it waits for a plan limit to reset, nothing is written for hours.
        waits = any(paused_until(events) + QUIET_MINUTES * 60 > time.time() for events in self.logs(name).values())
        return ("good", "running") if waits else ("warning", "ended without finishing")

    def logs(self, name, only=None):
        """The events of each department that has started, by its ID. Of one department all of them, else shortened for those that ended a while ago."""
        paths = [path for path in sorted((self.root / "runs" / name / "logs").glob("*.jsonl")) if only in (None, path.stem)]
        return {path.stem: list(_objects(_read(path, self.root))) if only else self._short_log(path) for path in paths}

    def _short_log(self, path):
        stat = path.stat()
        version = stat.st_size, stat.st_mtime_ns
        if path in SHORT and SHORT[path][0] == version:
            return SHORT[path][1]
        events = list(_objects(_read(path, self.root)))
        if time.time() - stat.st_mtime < SHORTEN_MINUTES * 60 or not ending(events):
            return events
        SHORT[path] = version, shortened(events)
        return SHORT[path][1]

    def beside(self, department, name, key):
        """One list or table from a file that the collector keeps for a department, such as its queue."""
        for path in (folder / name for folder in self.folders.get(department, ())):
            if path.is_file():
                try:
                    value = json.loads(_read(path, self.root))[key]
                except (ValueError, KeyError, TypeError):
                    return {}
                return value if isinstance(value, (list, dict)) else {}
        return {}

    def queued(self, department):
        return len(self.beside(department, "queue.json", "files"))

    def of(self, department):
        """The files of one department, without reading the manifests of all others."""
        return [entry for folder in self.folders.get(department, ()) for path in sorted(folder.glob("*/manifest.jsonl")) for entry in _objects(_read(path, self.root))]


SHORT = {}   # Logs of departments that ended, by path: (size and time of the file, shortened events). The page of a big pull would read gigabytes again and again.
SHORTEN_MINUTES = 35   # After the last event. Until then the pages that look at the last 30 minutes need every event.


def shortened(events):
    """What the pages of a whole pull need from the log of a department that has ended: one event for all alike in 10 minutes, with the number of `times`."""
    kept = {}
    for number, event in enumerate(events):
        name, text = str(event.get("event")), trouble(event)
        if name in ("job_finished", "paused"):
            key = number
        elif text or name in ("decision", "page", "archived"):
            key = name, text, int(moment(event.get("at")) // 600)
        else:
            continue
        before = kept.pop(key, None)   # Put at the end again, so that the order is that of the newest of each.
        short = {field: event[field] for field in ("event", "at", "status", "code", "category", "reason", "count", "url") if field in event and (field != "url" or text)}
        kept[key] = {**short, "tokens_in": spent(event) + (spent(before) if before else 0), "times": 1 + (times(before) if before else 0)}
    return [{"event": "first", "at": events[0].get("at")}, *kept.values(), {"event": "last", "at": events[-1].get("at")}]


def times(event):
    return event.get("times", 1)


def paused_until(events):
    """When a wait for the plan limit ends, if that is the last thing that a department did. Else 0."""
    last = events[-1] if events else {}
    return moment(last.get("at")) + whole(last.get("count")) if last.get("event") == "paused" else 0


def current_or(query):
    return Archive(query.get("archive", ""))


# ---------------------------------------------------------------- parts of pages
def months(archive, entries):
    """Which months the files cover: a table of years and months."""
    days, files = {}, Counter()
    for entry in entries:
        dates = span(entry)
        if not dates:
            continue
        for number in range(dates[0].toordinal(), dates[1].toordinal() + 1):
            current = date.fromordinal(number)
            days.setdefault((current.year, current.month), set()).add(current.day)
        year, month = dates[0].year, dates[0].month
        while (year, month) <= (dates[1].year, dates[1].month):
            files[year, month] += 1
            year, month = (year, month + 1) if month < 12 else (year + 1, 1)
    if not days:
        return '<p class="soft">No file has a known period.</p>'
    years = range(max(key[0] for key in days), min(key[0] for key in days) - 1, -1)
    rows = ""
    for year in list(years)[:60]:
        cells = ""
        for month in range(1, 13):
            covered, length = len(days.get((year, month), ())), calendar.monthrange(year, month)[1]
            note = f"{calendar.month_name[month]} {year}: {covered} of {length} days, {plural(files[year, month], 'file')}"
            inside = f'<a href="{archive.link("/files", month=f"{year}-{month:02}")}" title="{note}" aria-label="{note}">{files[year, month]}</a>' if covered else ""
            cells += f'<td class="{"full" if covered == length else "part" if covered else ""}">{inside}</td>'
        rows += f"<tr><th>{year}</th>{cells}</tr>"
    heads = "".join(f"<th>{calendar.month_abbr[month]}</th>" for month in range(1, 13))
    return (f'<table class="months"><tr><th></th>{heads}</tr>{rows}</table><p class="key soft"><i class="full"></i>every day covered<i class="part"></i>some days'
            '<i></i>nothing saved. The number is how many files cover the month. Uncertain periods are left out.</p>')


def is_log(entry):
    return entry.get("classification") in LOGS


def held(archive, entries):
    """The months of the call records, and one line for each other kind. Mixed together, minutes would hide gaps in the logs."""
    logs, kinds = [entry for entry in entries if is_log(entry)], {}
    for entry in entries:
        if not is_log(entry):
            kinds.setdefault(str(entry.get("classification")), []).append(entry)
    body = f"<p>Months that the call and incident logs cover:</p>{months(archive, logs)}" if logs or not kinds else ""
    rows = []
    for kind, files in sorted(kinds.items()):
        dates = [found for entry in files if (found := span(entry))]
        shown = f"{min(first for first, _ in dates)} to {max(last for _, last in dates)}" if dates else "unknown"
        department = {str(entry.get("department_id")) for entry in files}
        more = {"department": department.pop()} if len(department) == 1 else {}
        rows.append((f'<a href="{archive.link("/files", kind=kind, **more)}">{esc(kind.replace("_", " "))}</a>', len(files), shown))
    return body + (table(("Other records", "Files#", "Dates"), rows) if rows else "")


def file_rows(archive, entries, words=""):
    rows = []
    for entry in entries:
        kind, text = TEXT_STATUS.get(entry.get("extraction_status"), ("warning", "unknown"))
        name = entry.get("link_label") or entry.get("source_filename") or str(entry.get("original_path")).rsplit("/", 1)[-1]
        version = f' <span class="soft">version {esc(entry.get("version"))}</span>' if entry.get("version") != 1 else ""
        rows.append((f'<a href="{archive.link("/file", id=entry.get("version_id"), q=words)}">{esc(name)}</a>{version}', period(entry), esc(certainty(entry)), esc(entry.get("format")), size(entry.get("size")),
                     status(kind, text), esc(entry.get("department_id"))))
    return table(("File", "Period", "Certainty|", "Type", "Size#", "Text|", "Department|"), rows, "No file matches.")


def pull_rows(archive, found):
    rows = []
    for pull in reversed(found):
        summary = archive.summary(pull["id"])
        shown = ", ".join(f"{count} {OUTCOMES[name]}" for name, count in pull["totals"].items() if name in OUTCOMES and isinstance(count, int) and count)
        rows.append((f'<a href="{archive.link("/pull", id=pull["id"])}">{pull_time(pull["id"])}</a>', status(*archive.state(pull["id"], summary)), esc(shown or "nothing recorded yet"), esc(summary.get("mode"))))
    return table(("Pull|", "State|", "Result", "Mode"), rows, "No pull yet.")


def concerns(archive, entries):
    """What a person should look at before trusting these files. Each is a (kind, text, files) triple."""
    checks = (
        ("warning", "is a web page, not a document", "are web pages, not documents", lambda e: e.get("format") == "html" and is_log(e)),
        ("critical", "could not be read", "could not be read", lambda e: e.get("extraction_status") == "failed"),
        ("warning", "has no readable text, such as a scan", "have no readable text, such as scans", lambda e: e.get("extraction_status") == "unsupported"),
        ("warning", "has an uncertain period", "have uncertain periods", lambda e: certainty(e) == "uncertain"),
        ("warning", "has no known period", "have no known period", lambda e: certainty(e) == "unknown"),
        ("warning", "is smaller than 2 KB", "are smaller than 2 KB", lambda e: isinstance(e.get("size"), int) and e["size"] < 2000),
    )
    found = [(kind, f"{plural(len(hits), 'file')} {one if len(hits) == 1 else many}", hits) for kind, one, many, test in checks if (hits := [e for e in entries if test(e)])]
    copies = Counter(entry.get("sha256") for entry in entries)
    if same := [entry for entry in entries if copies[entry.get("sha256")] > 1]:
        found.append(("warning", f"{len(same)} files have the same content as another one", same))
    return found


def until_stop():
    """Seconds until the automatic stop, or None."""
    try:
        extended = DEADLINE.read_text() if DEADLINE.exists() else None
        return max(0, int(current_limit(extended, parse_settings(SETTINGS.read_text())) - float(UPTIME.read_text().split()[0])))
    except (OSError, ValueError, KeyError, Refused):
        return None


def host_tiles():
    tiles = []
    try:
        usage = shutil.disk_usage(BASE)
        tiles.append((f"Free of {size(usage.total)} for archives", size(usage.free)))
    except OSError:
        pass
    if (left := until_stop()) is not None:
        tiles.append(("Until the automatic stop", f"{left // 3600} h {left // 60 % 60} min"))
    return tiles


def tiles(items):
    return '<div class="tiles">' + "".join(f"<div><span>{esc(label)}</span><strong>{esc(value)}</strong></div>" for label, value in items) + "</div>"


# ---------------------------------------------------------------- the Wayback Machine
class Submissions(NamedTuple):
    first: dict
    last: dict
    latest: float
    saved_bytes: int
    known: int
    unknown: int
    limits: str = ""


def limit_history(db):
    now = time.time()
    windows = tuple(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - seconds))
                    for seconds in (3600, 86400, 604800))
    rows = [(esc(code), *(f"{count:,}" for count in counts)) for code, *counts in db.execute("""
        SELECT code,sum(at>=?),sum(at>=?),sum(at>=?),count(*) FROM events
        GROUP BY code ORDER BY count(*) DESC,code
    """, windows)]
    latest = db.execute("SELECT at,code,retry_at,scope FROM events ORDER BY at DESC,id DESC LIMIT 1").fetchone()
    last = ""
    if latest:
        at, code, until, scope = latest
        retry = f" · {esc(scope)} cooldown until {when(until)}" if moment(until) > now else ""
        last = f"<p>Latest — {when(at)} · {esc(code)}{retry}</p>"
    totals = table(("Reason", "1 hour#", "24 hours#", "7 days#", "All time#"), rows, "No refusals recorded.")
    return ("<section><h2>Wayback limits and service errors</h2>" + last + totals
            + '<p class="soft">Counts individual responses across runs. Earlier logs only recorded some URL limits.</p></section>')


def indexed_submissions(path, base):
    index = path.with_name("wayback.sqlite3")
    if not index.is_file() or index.is_symlink() or not index.resolve().is_relative_to(base.resolve()):
        return None
    with closing(sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        checkpoint = db.execute("SELECT bytes FROM checkpoint").fetchone()
        info = path.stat() if path.exists() else None
        if (info.st_size if info else 0) != (checkpoint[0] if checkpoint else 0):
            return None  # A legacy writer or pull has advanced the log.
        first, last = {}, {}
        for key, latest, saved in db.execute("SELECT key,latest,first_save FROM urls"):
            last[key] = json.loads(latest)
            if saved:
                first[key] = json.loads(saved)
        total, known, count = db.execute("SELECT sum(size),count(nullif(size,0)),count(*) FROM versions").fetchone()
        return Submissions(first, last, info.st_mtime if info else 0, total or 0, known, count - known, limit_history(db))


def legacy_submissions(path, base):
    if not path.is_file() or not path.resolve().is_relative_to(base.resolve()):
        return
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                yield from _objects(line)
    except OSError:
        return


def submissions(base=None):
    """Count first copies by address and known file sizes by successfully saved version."""
    base = base or BASE
    path, first, last, sizes = base / "wayback/submissions.jsonl", {}, {}, {}
    try:
        indexed = indexed_submissions(path, base)
        if indexed:
            return indexed
    except (sqlite3.Error, OSError, ValueError):
        pass  # Older installations can still serve the fingerprinted submission record.
    for line in legacy_submissions(path, base):
        if isinstance(url := line.get("url"), str):
            last[url] = line
            if line.get("status") != "saved":
                continue
            if line.get("first_copy_before") == "none":
                first[url] = line   # for good, also if a later version is submitted
            # Address-only submissions have no local checksum. A repeat result for the
            # same capture must not count again or erase a size we already know.
            version = line.get("sha256") or line.get("timestamp")
            key = (url, version if isinstance(version, str) else None)
            sizes[key] = sizes.get(key) or whole(line.get("size"))
    try:
        latest = path.stat().st_mtime
    except OSError:
        latest = 0
    known = sum(bool(value) for value in sizes.values())
    return Submissions(first, last, latest, sum(sizes.values()), known, len(sizes) - known)


def hero(record):
    """First copies and the source file sizes of all confirmed saves, including updates."""
    count = len(record.first)
    volume = ""
    if record.known:
        gb = f"{record.saved_bytes / 1e9:,.3f} GB" if record.saved_bytes >= 1_000_000 else "&lt;0.001 GB"
        volume = f"<p><b>{gb}</b> across {record.known:,} saved {'version' if record.known == 1 else 'versions'} with known file sizes"
        if record.unknown:
            volume += f" · {record.unknown:,} more with unknown size"
        volume += "</p>"
    elif record.unknown:
        volume = '<p class="soft">No file sizes recorded for these saves yet.</p>'
    return (f"<section class=\"hero\"><strong>{count:,}</strong><span>{'document is' if count == 1 else 'documents are'} in the Wayback Machine because of this project</span>"
            f'<p class="soft">Its public index had no copy when we looked, right before we asked for one.</p>{volume}</section>')


def counted(first, last, key, name):
    """One row for each category, kind or department: new, a newer copy, already there, not there yet."""
    rows = {}
    for url, line in last.items():
        group = "first" if url in first else line.get("status")
        group = group if group in ("first", "saved", "already_there") else "open"
        value = line.get(key)
        rows.setdefault(value if isinstance(value, str) else "unknown", Counter())[group] += 1
    order = sorted(rows.items(), key=lambda item: (-item[1]["first"], -sum(item[1].values()), item[0]))
    cells = [(name(value), *(f"{count[group]:,}" for group in ("first", "saved", "already_there", "open"))) for value, count in order]
    if len(cells) > 1:
        total = sum(rows.values(), Counter())
        cells.append(("<b>All</b>", *(f"<b>{total[group]:,}</b>" for group in ("first", "saved", "already_there", "open"))))
    return cells


def answered(line):
    """No run asks again. The same rule as is_final in submit.py, which allows three tries."""
    return line.get("status") in ("saved", "already_there", "failed") or whole(line.get("tries")) >= 3


def noted_progress(base=None):
    """What the latest Wayback job noted, and whether it is still running. It notes something at least every minute or so."""
    base = base or BASE
    note = next(_objects(_read(base / "wayback/progress.json", base).replace("\n", " ")), {})
    if not whole(note.get("total")) or whole(note.get("left")) > note["total"]:
        return {}, False
    running = note.get("state") in ("submitting", "waiting", "watching", "recovering") and time.time() - moment(note.get("at")) < 300
    return note, running


def percent(note):
    """Rounded down, so that 100% means that nothing is left."""
    return f"{(note['total'] - note['left']) * 1000 // note['total'] / 10:.1f}%"


def time_left(note, last):
    """At the pace of the last hours. Nothing before there is an hour of it, because it would only be a guess."""
    since = max(moment(note.get("started_at")), time.time() - 6 * 3600)
    hours = (time.time() - since) / 3600
    count = sum(answered(line) and moment(line.get("at")) >= since for line in last.values())
    if hours < 1 or count < 20:
        return "How long it takes shows after an hour of submitting."
    left = note["left"] / (count / hours)
    rest = f"{left / 24:.0f} days" if left >= 48 else f"{left:.0f} hours" if left >= 2 else "2 hours or less"
    return f"About {rest} of running at the pace of the last {plural(round(hours), 'hour')} ({count / hours / 60:.1f} a minute). This is a rough estimate."


def bar(parts, total, label):
    """`parts` are (class, words, count). The caller adds what is left, and closes the paragraph."""
    shapes, start = "", 0
    for name, _, count in parts:
        width = min(count / total * 100, 100 - start)
        shapes += f'<rect class="{name}" x="{start:.3f}%" y="0" width="{width:.3f}%" height="18"/>'
        start += width
    return f'<svg class="bar" role="img" aria-label="{esc(label)}">{shapes}</svg><p class="key">' + "".join(f'<i class="{name}"></i>{count:,} {words}' for name, words, count in parts)


def ended_wayback(note, start):
    """(kind, word, reason) of a job that is not running."""
    ago, left, state = pace_of(time.time() - moment(note.get("at"))), note["left"], note.get("state")
    more = f"{left:,} addresses are left. To go on: {start}" if left else "Nothing is left."
    if state == "complete":
        return ("warning", "Stopped", f"The latest job was complete {ago} ago. {more}") if left else ("good", "Finished", f"{ago} ago. {more}")
    if state == "ended":
        return "critical", "Stopped", f"The latest job ended early {ago} ago: {note.get('message')}. {more}"
    if state == "interrupted":
        return "warning", "Stopped", f"Someone stopped it {ago} ago. {more}"
    return "warning", "Stopped", f"No sign of it for {ago}. If its computer was asleep, it goes on by itself within a minute or so. Else: {start}"


def wayback_health(last, note, running, start):
    """(kind, word, reason). Texts are not escaped yet."""
    if not note:
        return "", "Not started", f"To start: {start}"
    if not running:
        return ended_wayback(note, start)
    if note.get("state") == "waiting":
        return "", "Waiting", f"Until {when(note.get('until'))}: {note.get('message')}. It goes on by itself"
    if note.get("state") == "recovering":
        return "", "Recovering", "After a session limit, at most one new capture per minute and one at a time for an hour."
    if note.get("state") == "watching":
        return "good", "Working", "Nothing is left. It waits for what the collection finds"
    now = time.time()
    since = max(moment(note.get("started_at")), now - 3600)
    lines = [line for line in last.values() if moment(line.get("at")) >= since and line.get("status") != "sent"]
    minutes = (now - since) / 60
    if minutes < 15:
        return "good", "Working", f"It started {pace_of(now - since)} ago. Its pace shows after 15 minutes"
    held = note.get("held") if isinstance(note.get("held"), dict) else {}
    lost = round(min(whole(held.get("seconds")) / 60, minutes))
    why = f" The Internet Archive held it up for {lost} of the last {minutes:.0f} minutes, mostly because {held.get('why')}." if lost >= 2 else ""
    if not lines:
        return "critical", "Needs attention", f"No result in the last {minutes:.0f} minutes.{why}"
    failed = [line for line in lines if line.get("status") in ("failed", "try_again")]
    pace = f"{len(lines) / minutes:.1f} addresses a minute"
    if len(lines) >= 20 and len(failed) * 2 >= len(lines):
        code = Counter(str(line.get("code")).replace("-", " ") for line in failed).most_common(1)[0][0]
        return "warning", "Needs attention", f"{len(failed)} of the last {len(lines)} addresses did not work, mostly: {code}.{why}"
    if len(lines) / minutes < SLOW_PACE or lost * 3 > minutes:
        return "warning", "Slow", f"{pace}, with a target of 3.{why or ' It noted no reason. Time asleep also counts.'}"
    return "good", "Working", f"{pace}.{why}"


def backlog(first, last, note, running):
    """A bar of the whole list over all runs, since one job often ends with the instance."""
    if not note:
        return ""
    total, left, state = note["total"], note["left"], note.get("state")
    ended = [line for url, line in last.items() if url not in first and answered(line)]
    there = sum(line["status"] in ("saved", "already_there") for line in ended)
    parts = [("new", "new to the Wayback Machine", len(first)), ("had", "already there", there), ("not", "could not be saved", len(ended) - there)]
    body = (f'<p><b>{percent(note)}</b> of the whole list is done, over all runs: {total - left:,} of {total:,} addresses have an answer</p>'
            + bar(parts, total, f"{percent(note)} done") + f'<i></i>{left:,} left</p>')
    if running and note.get("collecting") is True:
        body += "<p>A collection is running and can add more addresses, so the percentage can go down.</p>"
    if running and state == "submitting":
        body += f'<p class="soft">{time_left(note, last)}</p>'
    return body


def wayback(archive, _query):
    return wayback_page(submissions(), noted_progress(), START_WAYBACK)


def wayback_page(record, progress, start):
    first, last, latest = record.first, record.last, record.latest
    note, running = progress
    body = hero(record) + (f'<section><p><b>{percent(note)}</b> of the list is done, {note["left"]:,} left. <a href="/status">Progress and health</a></p></section>' if note else "")
    body += record.limits
    if not last:
        return "Wayback Machine", body + f'<section><p class="soft">Nothing was submitted yet: {start}</p></section>', running
    states = Counter(line.get("status") for url, line in last.items() if url not in first)
    body += tiles([("Had an older copy, now a new one", f"{states['saved']:,}"), ("Were already there", f"{states['already_there']:,}"),
                                ("Sent or to try again", f"{states['sent'] + states['try_again']:,}"), ("Could not be saved", f"{states['failed']:,}")])

    def words(value):
        return esc(value.replace("_", " "))
    heads = ("New to the Wayback Machine#", "Newer copy#", "Already there#", "Not there yet#")
    body += f"<section><h2>By category</h2>{table(('Category', *heads), counted(first, last, 'category', words))}</section>"
    body += f"<section><h2>By kind</h2>{table(('Kind', *heads), counted(first, last, 'classification', words))}</section>"
    body += f"<section><h2>By department</h2>{table(('Department', *heads), counted(first, last, 'department_id', esc))}</section>"
    newest = sorted(first.values(), key=lambda line: str(line.get("at")), reverse=True)[:25]
    rows = []
    for line in newest:
        stamp = str(line.get("timestamp"))
        copy = outside(f"https://web.archive.org/web/{stamp}/{line['url']}") if re.fullmatch(r"\d{14}", stamp) else esc(line["url"])
        rows.append((when(line.get("at")), words(str(line.get("classification"))), esc(line.get("department_id")), copy))
    body += f'<section><h2>The newest of them</h2><p class="soft">A copy can take 12 hours to appear.</p>{table(("Submitted|", "Kind", "Department", "Copy"), rows)}</section>'
    body += f'<p class="soft">From all runs. The latest answer came {pace_of(time.time() - latest)} ago. A document counts once, by its address.</p>'
    return "Wayback Machine", body, running or time.time() - latest < QUIET_MINUTES * 60


def pace_of(seconds):
    return f"{int(seconds)} s" if seconds < 120 else lasting(seconds)


# ---------------------------------------------------------------- pages. Each returns (title, HTML, refresh or not)
def overview_wayback(archive, record, note):
    progress = f"{percent(note)} of the list is done. " if note else ""
    return hero(record).replace("</section>", f'<p>{progress}<a href="{archive.link("/wayback")}">By category</a></p></section>')


def overview(archive, _query):
    found = pulls(archive.root)
    entries = [] if archive.is_large else archive.entries
    total = sum(entry["size"] for entry in entries if isinstance(entry.get("size"), int))
    body = tiles([*([] if archive.is_large else [("Files saved", len(entries)), ("Their size", size(total))]), ("Pulls", len(found)), *host_tiles()])
    record = submissions()
    if record.first or record.known or record.unknown:
        body = overview_wayback(archive, record, noted_progress()[0]) + body
    body += f"<section><h2>Latest pulls</h2>{pull_rows(archive, found[-5:])}</section>"
    if archive.is_large:
        body += '<section><h2>Departments</h2><p>There are too many files to show them all here. <a href="/live">Live</a> has the departments of the latest pull, each with its saved files.</p></section>'
    departments = {}
    for entry in entries:
        departments.setdefault((str(entry.get("department_id")), str(entry.get("publishing_agency"))), []).append(entry)
    for (department, agency), entries in sorted(departments.items()):
        body += (f'<section><h2>{esc(agency)}</h2><p><a href="{archive.link("/files", department=department)}">{plural(len(entries), "file")}</a></p>'
                 f"{held(archive, entries)}</section>")
    aside = sorted((path.name for path in (BASE / "previous").glob("*") if re.fullmatch(TAG, path.name)), reverse=True)
    if aside:
        links = "".join(f'<li><a href="/?archive={quote(tag)}">{pull_time(tag)}</a>, {plural(measure(BASE / "previous" / tag)[0], "file")} in total</li>' for tag in aside)
        body += f'<section><h2>Set aside</h2><p class="soft">Named after their latest pull. <a href="/">Current archive</a></p><ul>{links}</ul></section>'
    return "Overview", body, False


def doing(archive, department, events):
    """(what a department is doing now, whether that uses the model, files left in its queue)"""
    phase, queue = "", 0
    for event in events:
        if event.get("event") == "phase":
            phase = str(event.get("phase"))
        elif event.get("event") == "queue":
            queue = whole(event.get("count"))
        elif event.get("event") == "download":
            queue = max(0, queue - 1)
    left = queue if phase == "download" else archive.queued(department)
    if (until := paused_until(events)) > time.time():
        return f"Waiting for the plan limit to reset, until {datetime.fromtimestamp(until, timezone.utc):%H:%M} UTC", False, left
    if events and events[-1].get("event") in ("stop", "left_out"):
        return "Finishing", False, left
    if events and events[-1].get("event") == "waits_for_slot":
        return "Done with its files. Waiting for a free agent, to go on exploring", False, left
    if phase == "seed" and any((folder / "memory.json").exists() for folder in archive.folders.get(department, ())):
        return "Reopening pages it knows, to look for new links", False, left
    return *PHASES.get(phase, ("Starting", False)), left


def tabs(archive, path, query, options):
    """Links to the views of a page: (value, name). The first is the default."""
    chosen = query.get("view") if query.get("view") in [value for value, _ in options] else options[0][0]
    kept = {key: query.get(key) for key in ("pull", "id", "still")}
    links = " ".join(f"<b>{name}</b>" if value == chosen else f'<a href="{archive.link(path, **kept, view=value)}">{name}</a>' for value, name in options)
    return chosen, f'<p class="tabs">{links}</p>'


def spent(event):
    return whole(event.get("tokens_in")) + whole(event.get("tokens_out"))


def ending(events):
    """The event that ended a department, or nothing."""
    return next((event for event in reversed(events) if event.get("event") == "job_finished"), None)


def result(end):
    if not end:
        return status("critical", "cut off")
    return status(*ENDS.get(str(end.get("reason")), ("warning", str(end.get("reason")).replace("_", " "))))


def department_link(archive, pull, department, view=""):
    return f'<a href="{archive.link("/department", pull=pull, id=department, view=view)}">{esc(department)}</a>'


# ---------------------------------------------------------------- how long a pull still takes
def likely(lengths, ages):
    """[(length, weight)] of how long a department takes. Those that are still running count as "longer than their age" (Kaplan-Meier):
    without them it would always look nearly done, because the short ones end first."""
    left, still, found = len(lengths) + len(ages), 1.0, []
    for length, ended in sorted([(length, True) for length in lengths] + [(age, False) for age in ages], key=lambda item: (item[0], not item[1])):
        if ended:
            found.append((length, still / left))
            still -= still / left
        left -= 1
    return found


def is_aside(events):
    """Whether it goes through its files without one of the workers. See orchestration/slots.py."""
    return next((event["event"] != "has_slot" for event in reversed(events) if event.get("event") in ("stepped_aside", "has_slot")), False)


def time_range(lengths, running, waiting, workers, aside=0):
    """Seconds until a pull ends, as (from, to): eight of ten invented endings are within it. None if too little is known.

    `lengths` are of departments that have ended. `running` has (age, seconds for its queue, the most seconds of exploring after
    that queue, or None if only the queue is left) for each that has not. The last `aside` of them do not keep a worker busy.
    """
    if len(lengths) < 10:
        return None
    chance = random.Random(1)   # The same numbers give the same answer, so the page does not flicker.
    known = likely(lengths, [age for age, _, after in running if after is not None])
    values, weights = zip(*known)
    ends, later = [], []
    for age, _, _ in running:
        longer = [(length - age, weight) for length, weight in known if length > age]
        later.append(tuple(zip(*longer)) if longer else ((600, 1800, 3600), (1, 1, 1)))
    rounds = 200 if waiting < 1000 else 50   # The more departments, the less the endings differ.
    for _ in range(rounds):
        free = [queue if after is None else max(chance.choices(*more)[0], queue and queue + after * chance.uniform(0.1, 1))
                for (_, queue, after), more in zip(running, later)]
        free, rest = free[:len(free) - aside], free[len(free) - aside:]
        free += [0] * max(0, workers - len(free))
        heapq.heapify(free)
        for length in chance.choices(values, weights, k=waiting):
            heapq.heapreplace(free, free[0] + length)   # The next one begins where the first worker is free.
        ends.append(max(free + rest))
    ends.sort()
    return ends[rounds // 10], ends[-rounds // 10 - 1]


LENGTHS = {}   # Of the departments of finished pulls, which do not change, by folder.


def length_of(events):
    """Seconds that a department took, without waits for the plan limit. None if it did not end by itself."""
    end = ending(events)
    if not end or end.get("reason") in ("llm_error", "internal_error", "archive_storage_limit"):
        return None
    return max(0, moment(end.get("at")) - moment(events[0].get("at")) - sum(whole(event.get("count")) for event in events if event.get("event") == "paused"))


def lengths_for(archive, name, mode, logs):
    """From this pull once it has enough of its own, because it can differ from earlier ones. Else also from the latest ones of the same mode."""
    own = [length for events in logs.values() if (length := length_of(events)) is not None]
    if len(own) >= 15:
        return own
    earlier = []
    for pull in reversed(pulls(archive.root)):
        if pull["id"] >= name or pull["status"] != "finished" or len(earlier) >= 20:
            continue
        folder = archive.root / "runs" / pull["id"]
        if folder not in LENGTHS:
            LENGTHS[folder] = archive.summary(pull["id"]).get("mode"), [length for events in archive.logs(pull["id"]).values() if (length := length_of(events)) is not None]
        earlier += LENGTHS[folder][1] if LENGTHS[folder][0] == mode else []
    return own + earlier


def work_left(events, minutes, now):
    """(age in seconds, seconds for its queue or 0, the most seconds of exploring after it or None if there is none, words for the table)"""
    first, phase, since, loading, waits, looked = moment(events[0].get("at")) if events else now, "", now, 0, 0, False
    queue, took = 0, []
    for event in events:
        at = moment(event.get("at"))
        if event.get("event") == "phase":
            loading += at - since if phase == "download" else 0
            phase, since = str(event.get("phase")), at
            looked = looked or phase == "second_look"
        elif event.get("event") == "paused":
            waits += whole(event.get("count"))
        elif event.get("event") == "queue":
            queue, took = whole(event.get("count")), [at]
        elif event.get("event") == "download":
            queue, took = max(0, queue - 1), [*took, at]
    age = max(0, now - first - waits)
    if events and events[-1].get("event") in ("stop", "left_out"):
        return age, 0, None, "almost nothing"
    explored = max(0, age - loading - (now - since if phase == "download" else 0))
    over = looked or bool(minutes and explored >= minutes * 60)   # The queue comes last then. Before, exploring goes on after it.
    after = None if over else max(0, minutes * 60 - explored)
    if paused_until(events) > now:
        return age, 0, 0, ""
    more = f"at most {about(minutes * 60 - explored)} of exploring" if minutes and not over else "" if over else "exploring"
    if phase != "download":
        return age, 0, 0, "nearly done exploring" if over else more if minutes else ""
    recent = took[-60:]
    if queue and (len(recent) < 6 or now - recent[0] < 60):
        return age, 0, 0, "" if over else f"its queue, then {more}"
    rest = queue * (now - recent[0]) / (len(recent) - 1) if queue else 0
    return age, rest, after, f"about {about(rest)} for its queue" + ("" if over else f", then {more}")


def about(seconds):
    """Rounded, because nothing here is exact."""
    minutes = seconds / 60
    if minutes < 55:
        return f"{max(5, 5 * round(minutes / 5))} min"
    half = round(minutes / 30) / 2 if minutes < 360 else round(minutes / 60)
    return f"{half:g} hour" + ("" if half == 1 else "s")


def progress_of(archive, name, summary, logs, requested, ended, running):
    """(a bar of the departments of a pull, the time that it took, and about how long it still takes; a warning if the instance stops before that)"""
    now, total, early = time.time(), max(len(requested), len(logs)), ""
    if not total:
        return "", ""
    working = len(logs) - len(ended)
    waiting = max(0, total - len(logs))
    parts = [("new", "ended", len(ended)), ("had", "working now", working)]
    events = [event for one in logs.values() for event in one]
    start = moment(summary.get("started_at")) or min((moment(event.get("at")) for event in events), default=now)
    until = now if running else moment(summary.get("finished_at")) or max((moment(event.get("at")) for event in events), default=start)
    body = (f"<p><b>{len(ended)} of {plural(total, 'department')}</b> ended. Time {'so far' if running else 'taken'}: {lasting(until - start)}</p>"
            + bar(parts, total, f"{len(ended)} of {total} ended") + f"<i></i>{waiting} not started</p>")
    if running:
        minutes = whole(summary.get("exploring_minutes"))
        active = sorted(((is_aside(one), work_left(one, minutes, now)[:3]) for department, one in logs.items() if department not in ended), key=lambda item: item[0])
        aside, active = sum(item[0] for item in active), [item[1] for item in active]
        resumes = max((paused_until(one) for one in logs.values()), default=0)
        found = time_range(lengths_for(archive, name, summary.get("mode"), logs), active, waiting, max(1, min(64, whole(summary.get("workers")) or 1)), aside)
        if resumes > now:
            body += f"<p>{status('warning', f'Waiting for the plan limit to reset, until {datetime.fromtimestamp(resumes, timezone.utc):%H:%M} UTC')}</p>"
        if not found:
            body += '<p class="soft">How long it still takes shows once 10 departments have ended, in this pull or earlier ones.</p>'
        elif not working and not waiting:
            body += "<p>It is finishing.</p>"
        else:
            low, high = about(found[0]), about(found[1])
            short = low.split()[0] if low.split()[1].rstrip("s") == high.split()[1].rstrip("s") else low
            span_of = low if low == high else f"{short} to {high}"
            body += (f"<p>Roughly <b>{span_of}</b> left{' after that' if resumes > now else ''}</p><p class=\"soft\">A guess from how long departments took so far. The last ones are often the longest. "
                     "Waits for the plan limit that are still to come are not included.</p>")
            stop = until_stop()
            if stop is not None and found[1] + max(0, resumes - now) > stop:
                early = f"The instance stops in {lasting(stop)}, which may be too early. To extend, on the instance: sudo archival extend 2h"
    return body, early


class Pull(NamedTuple):
    """What the live page and the status page both need to know. It reads the logs only, not the manifests."""
    name: str
    latest: bool
    summary: dict
    kind: str
    state: str
    logs: dict
    requested: list
    ended: set

    @property
    def running(self):
        return self.state == "running"

    def progress(self, archive):
        return progress_of(archive, self.name, self.summary, self.logs, self.requested, self.ended, self.running)


def pull_now(archive, name=""):
    """The pull of that name, or the latest one, or None."""
    found = pulls(archive.root)
    if not found:
        return None
    name = name or found[-1]["id"]
    summary = archive.summary(name)
    kind, state = archive.state(name, summary)
    logs, requested = archive.logs(name), summary.get("departments_requested")
    return Pull(name, name == found[-1]["id"], summary, kind, state, logs, [str(item) for item in requested] if isinstance(requested, list) else [],
                {department for department, events in logs.items() if ending(events) or state != "running"})


def collector_health(pull, early=""):
    """(kind, word, reason). Texts are not escaped yet."""
    now, logs = time.time(), pull.logs
    bad = [str((ending(events) or {}).get("reason")) for department, events in logs.items() if department in pull.ended and (ending(events) or {}).get("reason") != "finished"]
    unfinished = f"{len(bad)} of {plural(len(pull.ended), 'ended department')} did not finish, mostly: {ENDS.get(top := Counter(bad).most_common(1)[0][0], ('', top))[1]}" if bad else ""
    if not pull.running:
        if pull.state == "finished":
            return ("warning" if len(bad) * 4 >= max(4, len(pull.ended)) else "good"), "Finished", f"{when(pull.summary.get('finished_at'))}. {unfinished or 'Every department finished'}"
        return ("critical", "Failed", "At least one department failed") if pull.kind == "critical" else ("critical", "Stopped", "It ended without finishing. To go on, on the instance: sudo archival collect police --no-wayback --then-stop -- --live --continue")
    until = max((paused_until(events) for events in logs.values()), default=0)
    if until > now and not early:
        return "", "Waiting", f"For the plan limit of the model to reset, until {datetime.fromtimestamp(until, timezone.utc):%H:%M} UTC. It goes on by itself"
    active = {department: now - moment(events[-1].get("at")) for department, events in logs.items() if events and department not in pull.ended}
    stuck = [department for department, quiet in active.items() if quiet > STUCK_MINUTES * 60 and logs[department][-1].get("event") != "waits_for_slot"]
    aside = sum(is_aside(logs[department]) for department in active)
    errors = sum(event.get("event") == "llm_error" and now - moment(event.get("at")) < 1800 for events in logs.values() for event in events)
    try:
        free = shutil.disk_usage(BASE).free
    except OSError:
        free = LOW_SPACE
    troubles = [text for test, text in (
        (early, early), (free < LOW_SPACE, f"Only {size(free)} are free for archives"), (errors >= 3, f"The model did not answer {errors} times in the last 30 minutes"),
        (stuck, f"No news for {STUCK_MINUTES} minutes from {', '.join(stuck[:3])}{' and others' if len(stuck) > 3 else ''}"), (len(pull.ended) >= 5 and len(bad) * 4 >= len(pull.ended), unfinished)) if test]
    if troubles:
        return "warning", "Needs attention", ". ".join(troubles)
    return "good", "Working", (f"{plural(len(active), 'department')} at work{f' ({aside} of them only with slow files)' if aside else ''}, the latest news {pace_of(max(0, min(active.values())))} ago" if active else "It is starting or finishing") + (f". {unfinished}" if unfinished else "")


# ---------------------------------------------------------------- what is running
def job(title, health, body="", running=False):
    """One section, without another one in it, so that a Mac can take it out of the page. See dashboard_local.py."""
    kind, word, reason = health
    return f'<section class="job{" on" if running else ""}"><h2>{title}</h2><p class="health">{status(kind, word)}</p><p>{esc(reason)}</p>{body}</section>'


COLLECTOR, WAYBACK = "Collector, on AWS", "Wayback Machine, from {}"


def collector_job(archive):
    pull = pull_now(archive)
    if not pull:
        return job(COLLECTOR, ("", "Not started", "There was no collection yet"))
    left, (progress, early) = until_stop(), pull.progress(archive)
    stop = "" if left is None or early else f'<p class="soft">The instance stops in {lasting(left)} at the latest.</p>'
    return job(COLLECTOR, collector_health(pull, early), progress + stop + f'<p><a href="{archive.link("/live")}">What each department is doing</a></p>', pull.running)


def wayback_job(record, progress, start, place):
    note, running = progress
    link = '<p><a href="/wayback">What was submitted</a></p>' if record.last else ""
    return job(WAYBACK.format(place), wayback_health(record.last, note, running, start), backlog(record.first, record.last, note, running) + link, running)


def status_page(archive, _query):
    return "Status", collector_job(archive) + wayback_job(submissions(), noted_progress(), START_WAYBACK, "AWS"), True


def live(archive, query):
    """What each department of a pull is doing, by default of the latest. It reads the logs only, not the manifests."""
    pull = pull_now(archive, query.get("pull"))
    if not pull:
        return "Live", '<section><p class="soft">No pull yet.</p></section>', False
    name, latest, summary, kind, state, logs, requested, ended = pull
    running, now = pull.running, time.time()
    everything = [event for events in logs.values() for event in events]
    waiting = [department for department in requested if department not in logs]
    body = f'<p>{status(kind, state)} <a href="{archive.link("/pull", id=name)}">Pull of {pull_time(name)}</a></p>'
    if not running and latest:
        body += '<p class="soft">Nothing is being collected now. This is the latest pull.</p>'
    if latest:
        body += f'<p><b>{len(ended)} of {plural(max(len(requested), len(logs)), "department")}</b> ended. <a href="{archive.link("/status")}">Progress and health</a></p>'
    else:
        body += f"<section><h2>Progress</h2>{pull.progress(archive)[0]}</section>"
    body += tiles([("Files saved", f"{sum(times(event) for event in everything if event.get('event') == 'archived'):,}"),
                   ("Model tokens used", f"{sum(map(spent, everything)):,}"),
                   ("Tokens in the last 10 minutes", f"{sum(spent(event) for event in everything if spent(event) and now - moment(event.get('at')) < 600):,}"), *host_tiles()])
    view, links = tabs(archive, "/live", query, (("departments", "Departments"), ("pace", "Pace"), ("problems", "Problems")))
    body += links
    if view == "pace":
        body += pace(everything)
    elif view == "problems":
        body += problems(archive, name, logs)
    else:
        body += departments_now(archive, name, logs, ended, running, whole(summary.get("exploring_minutes")))
        if waiting:
            body += f'<section><h2>{"Not started yet" if running else "Never started"}: {len(waiting):,}</h2><p>{", ".join(esc(department) for department in waiting[:ROWS])}{f" and {len(waiting) - ROWS:,} more" if len(waiting) > ROWS else ""}</p></section>'
    return "Live", body, running


def departments_now(archive, name, logs, ended, running, minutes):
    active, done, now = [], [], time.time()
    for department, events in logs.items():
        used, files = f"{sum(map(spent, events)):,}", sum(times(event) for event in events if event.get("event") == "archived")
        first, last = (moment(events[0].get("at")), moment(events[-1].get("at"))) if events else (now, now)
        shown = department_link(archive, name, department)
        if department in ended:
            done.append((last, department, (shown, result(ending(events)), files, used, lasting(last - first))))
            continue
        text, model, left = doing(archive, department, events)
        news = next((event for event in reversed(events) if event.get("event") != "phase"), {})
        active.append((not model, text, (shown, esc(text), status("good", "yes") if model else "no", files, left, used, lasting(now - first), work_left(events, minutes, now)[3] or "not known", described(news), age(events))))
    body = ""
    if running:
        active.sort(key=lambda item: item[:2])
        body += "<section><h2>Working now</h2>" + table(("Department", "What it is doing", "Uses credits|", "Saved#", "In queue#", "Tokens#", "Time so far|", "Still to come", "Latest event", "When|"), [row for _, _, row in active], "No department at this moment.") + "</section>"
    if done:
        done.sort(key=lambda item: item[0], reverse=True)
        note = f'<p class="soft">The newest {ROWS} of {len(done):,}.</p>' if len(done) > ROWS else ""
        body += f"<section><h2>Ended</h2>{note}" + table(("Department", "Result", "Saved#", "Tokens#", "Time|", "Left in queue#"), [(*row, archive.queued(department)) for _, department, row in done[:ROWS]]) + "</section>"
    return body


def age(events):
    """How long ago the last event was. Long silence is marked, unless it is a wait for the plan limit."""
    quiet = time.time() - max(moment(events[-1].get("at")) if events else 0, paused_until(events))
    text = "waiting" if quiet < 0 else "just now" if quiet < 60 else f"{lasting(quiet)} ago"
    return status("warning", text) if quiet > QUIET_MINUTES * 60 else text


def described(event):
    return happened(event) + (f"<br>{outside(event.get('url'))}" if event.get("url") else "")


def pace(events):
    """What happened in every 10 minutes, newest first."""
    slots = {}
    for event in events:
        if at := moment(event.get("at")):
            slot = slots.setdefault(int(at // 600), Counter())
            slot.update({"tokens": spent(event), str(event.get("event")): times(event)})
    rows = [(f"{datetime.fromtimestamp(slot * 600, timezone.utc):%m-%d %H:%M}", f"{count['tokens']:,}", count["decision"], count["page"], count["archived"], count["llm_error"]) for slot, count in sorted(slots.items(), reverse=True)[:144]]
    return "<section><h2>Pace, for every 10 minutes</h2>" + table(("From (UTC)|", "Tokens#", "Model turns#", "Pages read#", "Files saved#", "Model errors#"), rows) + "</section>"


def trouble(event):
    """Why something was not saved or done, in plain words, or nothing."""
    name, code = event.get("event"), str(event.get("code") or "").replace("_", " ")
    if name == "resource" and event.get("status") not in ("collected", "unchanged"):
        return f"{OUTCOMES.get(event.get('status'), event.get('status'))} ({code})"
    if name in ("tool_refused", "llm_error", "job_error", "handoff_refused", "memory_unreadable", "queue_unreadable"):
        named = {"tool_refused": "The agent asked for something that is not possible", "llm_error": "The model did not answer"}.get(name, name.replace("_", " "))
        return ": ".join(str(part).replace("_", " ") for part in (named, event.get("category"), code) if part)
    return ""


def problems(archive, pull, logs):
    """The same trouble in one department is one line."""
    groups = {}
    for department, events in logs.items():
        for event in events:
            if text := trouble(event):
                groups.setdefault((department, text), []).append(event)
    rows = []
    for (department, text), events in sorted(groups.items(), key=lambda item: -sum(map(times, item[1])))[:ROWS]:
        examples = list(dict.fromkeys(str(event["url"]) for event in reversed(events) if event.get("url")))[:3]
        rows.append((department_link(archive, pull, department, "problems"), esc(text), sum(map(times, events)), esc(str(events[-1].get("at"))[11:19]), "<br>".join(map(outside, examples))))
    body = "<section><h2>What did not work</h2>" + table(("Department", "What", "Times#", "Last|", "Newest examples"), rows, "Nothing so far.") + "</section>"
    wanted = ((esc(department), esc(host), outside(item.get("example_url")), esc(item.get("reason"))) for department in logs for host, item in sorted(archive.beside(department, "sources.json", "pending_domains").items()) if isinstance(item, dict))
    return body + "<section><h2>Sites waiting for your approval</h2>" + table(("Department", "Site", "Example", "Why"), list(islice(wanted, ROWS)), "None.") + "</section>"


# ---------------------------------------------------------------- one department
def steps(events):
    """The log in parts: each turn of the model with what followed, and the work without the model between them."""
    found, asked, turn = [], None, 0   # `asked` is the question to the model that has no answer yet.

    def part(title, event):
        return {"title": title, "at": event.get("at"), "events": [], "tokens": 0, "thought": 0}
    for event in events:
        name, phase = event.get("event"), str(event.get("phase"))
        if name == "decision":
            turn += 1
            step = asked or part("", event)
            found.append({**step, "title": f"Turn {turn} of the model", "tokens": spent(event), "thought": max(0, moment(event.get("at")) - moment(step["at"]))})
            asked = None
        elif name == "phase" and phase == "decide":
            asked = part("Waiting for the model", event)
        elif name == "phase" and phase != "act":   # What follows "act" belongs to the turn that has just begun.
            found += [asked] if asked and asked["events"] else []
            asked = None
            found.append(part(PHASES.get(phase, (phase,))[0], event))
        elif name != "phase":
            if not asked and not found:
                found.append(part("Start", event))
            (asked or found[-1])["events"].append(event)
    return found + ([asked] if asked else [])


def summed(events):
    """What happened in one part, in one line."""
    count, reasons = Counter(), Counter()
    for event in events:
        name, code = event.get("event"), str(event.get("code") or "")
        if name == "tool" and event.get("tool") in ("download_document", "download_series"):
            count["queued"] += sum(int(number or 1) for number in re.findall(r"(?:(\d{1,6}) )?queued", code))
        elif name == "skipped":
            reasons[str(event.get("reason")).replace("_", " ")] += 1
        elif trouble(event):
            count["trouble"] += 1
        elif name == "noted":
            count["noted"] += whole(event.get("count"))
        else:
            count[name] += 1
    parts = [text for key, text in (("page", f"read {plural(count['page'], 'page')}"), ("queued", f"chose {plural(count['queued'], 'file')}"), ("archived", f"saved {plural(count['archived'], 'file')}"),
                                    ("noted", f"noted the address of {plural(count['noted'], 'file')}")) if count[key]]
    if reasons:
        parts.append(f"skipped {plural(sum(reasons.values()), 'link')} ({', '.join(f'{number} {reason}' for reason, number in reasons.most_common(4))})")
    if count["trouble"]:
        parts.append(plural(count["trouble"], "problem"))
    return ", ".join(parts) or "nothing new"


def step_view(archive, events, query):
    found, limit = steps(events), 1000 if query.get("all") else 25
    shown = found[:-limit - 1:-1]
    body = ""
    for number, step in enumerate(shown):
        facts = [str(step["at"])[11:19], step["title"], summed(step["events"])] + ([f"{step['tokens']:,} tokens, {step['thought']:.0f} s to answer"] if step["tokens"] else [])
        lines = "".join(f"<li>{esc(str(event.get('at'))[11:19])} {described(event)}</li>" for event in step["events"][:-101:-1])
        more = f"<p class=\"soft\">Only the newest 100 of {len(step['events'])} are shown.</p>" if len(step["events"]) > 100 else ""
        body += f"<details{' open' if number == 0 else ''}><summary>{' · '.join(esc(fact) for fact in facts)}</summary>{more}<ul>{lines}</ul></details>"
    everything = "" if len(shown) == len(found) else f' <a href="{archive.link("/department", **{key: query.get(key) for key in ("pull", "id", "still")}, all="1")}">Show all</a>'
    return f'<section><h2>Step by step</h2><p class="soft">Newest first, {len(shown)} of {len(found)}. Open a line for details. The agent gives a reason only from a fixed list, and its other thoughts are not recorded.{everything}</p>{body}</section>'


def queue_view(archive, department, _events, _query):
    files = archive.beside(department, "queue.json", "files")
    files = [item for item in (files.values() if isinstance(files, dict) else files) if isinstance(item, dict)]
    kinds = Counter(str(item.get("classification")).replace("_", " ") for item in files)
    rows = [(esc(item.get("label")), esc(str(item.get("classification")).replace("_", " ")), esc(item.get("day") or "unknown"), outside(item.get("url")), outside(item.get("discovered_on"))) for item in files[:ROWS]]
    return ("<section><h2>Chosen, and not downloaded yet</h2><p class=\"soft\">Calls come first and meetings last. The list on the disk can be some files behind.</p>" + table(("Kind", "Files#"), [(esc(kind), number) for kind, number in kinds.most_common()], "The queue is empty.") + "</section>"
            + (f"<section><h2>{'The files' if len(files) <= ROWS else f'{ROWS} of the files'}</h2>{table(('File', 'Kind', 'Date|', 'Address', 'Found on'), rows)}</section>" if rows else ""))


def skipped_view(archive, department, events, _query):
    skipped = [event for event in events if event.get("event") == "skipped"]
    reasons = Counter(str(event.get("reason")).replace("_", " ") for event in skipped)
    left = archive.beside(department, "left-out.json", "files")
    left = [item for item in (left.values() if isinstance(left, dict) else left) if isinstance(item, dict)]
    noted = [item for item in left if item.get("why") == "address_only"]
    left = [item for item in left if item.get("why") != "address_only"]
    body = "<section><h2>Links that the agent decided against</h2>" + table(("Reason", "Links#"), [(esc(reason), number) for reason, number in reasons.most_common()], "None in this pull.") + "</section>"
    if skipped:
        body += f"<section><h2>The newest of them</h2>{table(('Time|', 'Reason', 'Address'), [(esc(str(event.get('at'))[11:19]), esc(str(event.get('reason')).replace('_', ' ')), outside(event.get('url'))) for event in skipped[:-ROWS - 1:-1]])}</section>"
    rows = [(esc(" · ".join(str(item[key]) for key in ("label", "heading") if item.get(key))), esc(str(item.get("why")).replace("_", " ")), outside(item.get("url"))) for item in left[:ROWS]]
    return body + f"<section><h2>Left out by your rules{f': {len(left)}' if left else ''}</h2><p class=\"soft\">From all pulls. Written when a department ends.</p>{table(('File', 'Rule', 'Address'), rows)}</section>" + (
        f"<section><h2>Only the address is noted, for the Wayback Machine: {len(noted):,}</h2>{table(('File', 'Kind', 'Address'), [(esc(item.get('label')), esc(str(item.get('classification')).replace('_', ' ')), outside(item.get('url'))) for item in noted[:ROWS]])}</section>" if noted else "")


def saved_view(archive, department, events, _query):
    pull = {event.get("version_id") for event in events if event.get("event") == "archived"}
    entries = [entry for entry in archive.of(department) if entry.get("version_id") in pull]
    entries.sort(key=lambda entry: str(entry.get("collected_at")), reverse=True)
    return f'<section><h2>Saved by this pull</h2><p><a href="{archive.link("/files", department=department)}">All files of this department</a></p>{file_rows(archive, entries[:ROWS])}</section>'


def department_page(archive, query):
    """How the agent of one department works in one pull."""
    pull, department = query.get("pull", ""), query.get("id", "")
    summary = archive.summary(pull)
    events = archive.logs(pull, department).get(department)
    if events is None:
        raise Refused("this department has not started in this pull")
    running, end = archive.state(pull, summary)[1] == "running", ending(events)
    count = Counter(event.get("event") for event in events)
    first, last = (moment(events[0].get("at")), moment(events[-1].get("at"))) if events else (0, 0)
    if running and not end:
        text, model, left = doing(archive, department, events)
        now = f"{status('good', text)}{' (uses credits)' if model else ''}, {age(events)}"
        last = time.time()
    else:
        now, left = result(end), archive.queued(department)
    body = f'<p>{now}</p><p class="soft"><a href="{archive.link("/live", pull=pull)}">All departments</a> of the pull of {pull_time(pull)}</p>'
    noted = sum(whole(event.get("count")) for event in events if event.get("event") == "noted")
    body += tiles([("Files saved", f"{count['archived']:,}"), ("Addresses noted", f"{noted:,}"), ("In the queue", f"{left:,}"), ("Pages read", f"{count['page']:,}"), ("Links skipped", f"{count['skipped']:,}"), ("Model turns", count["decision"]),
                   ("Model tokens used", f"{sum(map(spent, events)):,}"), ("Time", lasting(last - first))])
    view, links = tabs(archive, "/department", query, (("steps", "Step by step"), ("queue", "Queue"), ("skipped", "Skipped"), ("problems", "Problems"), ("saved", "Saved files")))
    if view == "steps":
        shown = step_view(archive, events, query)
    elif view == "problems":
        shown = problems(archive, pull, {department: events})
    else:
        shown = {"queue": queue_view, "skipped": skipped_view, "saved": saved_view}[view](archive, department, events, query)
    return esc(department), body + links + shown, running and not end


def pull_list(archive, _query):
    return "Pulls", f"<section>{pull_rows(archive, pulls(archive.root))}</section>", False


def pull_page(archive, query):
    name = query.get("id", "")
    summary, results, events = archive.pull(name)
    kind, state = archive.state(name, summary)
    entries = [entry for entry in archive.entries if entry.get("run_id") == name]
    totals = summary.get("totals") if isinstance(summary.get("totals"), dict) else {}
    body = f'<p>{status(kind, state)} <span class="soft">{esc(name)}</span> <a href="{archive.link("/live", pull=name)}">What each department did</a></p>'
    if summary.get("finished_at"):
        body += f'<p class="soft">Finished {when(summary["finished_at"])}, mode {esc(summary.get("mode"))}, work limits {"off" if summary.get("no_limits") else "on"}</p>'
    tokens = sum(whole(event.get(key)) for _, event in events for key in ("tokens_in", "tokens_out"))
    body += tiles([("Files saved", len(entries)), ("Looked relevant", totals.get("relevant_discovered", "–")), ("Refused by the site", totals.get("access_denied", "–")),
                   ("Model tokens used", f"{tokens:,}")])
    notes = [f"<li>{status(level, text)}: {', '.join(file_link(archive, entry) for entry in files[:8])}{' and more' if len(files) > 8 else ''}</li>" for level, text, files in concerns(archive, entries)]
    departments = summary.get("departments") if isinstance(summary.get("departments"), dict) else {}
    for item in departments.values():
        if isinstance(item, dict):
            notes += [f"<li>{status('warning', gap)}</li>" for gap in (item.get("known_gaps") or [])[:50] if not re.match(rf"({'|'.join(OUTCOMES)}) \(", str(gap))]   # those are under "Not saved"
            if item.get("error"):
                notes.append(f"<li>{status('critical', item['error'])}</li>")
    body += f"<section><h2>Worth checking</h2>{'<ul>' + ''.join(notes) + '</ul>' if notes else status('good', 'nothing stands out')}</section>"
    pending = {str(item.get("host")): item for result in results for item in result.get("pending_domains") or [] if isinstance(item, dict)}
    if pending:
        body += "<section><h2>Sites waiting for your approval</h2>" + table(("Site", "Found on", "Why the agent wants it"), [(esc(host), outside(item.get("found_on")), esc(item.get("reason"))) for host, item in pending.items()]) + "</section>"
    if entries:
        body += f"<section><h2>What they cover</h2>{held(archive, entries)}</section>"
    body += f"<section><h2>Files saved by this pull</h2>{file_rows(archive, entries)}</section>"
    others = [item for result in results for item in result.get("resources") or [] if isinstance(item, dict) and item.get("status") != "collected"]
    if others:
        body += "<section><h2>Not saved</h2>" + table(("Link", "Result", "Reason", "Address"), [
            (esc(item.get("label")), esc(OUTCOMES.get(item.get("status"), item.get("status"))), esc(item.get("code")), outside(item.get("source_url"))) for item in others[:ROWS]]) + "</section>"
    limit = 1000 if query.get("all") else 40
    shown = events[-limit:]
    more = f' <a href="{archive.link("/pull", id=name, all="1")}">Show more</a>' if len(events) > len(shown) else ""
    body += f'<section><h2>Activity</h2><p class="soft">Newest first, {len(shown)} of {plural(len(events), "event")}.{more}</p>' + table(("Time|", "What happened", "Address"), [
        (esc(str(event.get("at"))[11:19]), happened(event), outside(event.get("url"))) for _, event in reversed(shown)]) + "</section>"
    return f"Pull of {pull_time(name)}", body, state == "running"


def file_link(archive, entry):
    return f'<a href="{archive.link("/file", id=entry.get("version_id"))}">{esc(entry.get("link_label") or entry.get("source_filename") or "unnamed")}</a>'


def outside(url):
    """A link to the source website. It opens only if it is an ordinary HTTPS address."""
    text = str(url or "")
    return f'<a href="{html.escape(text)}" rel="noreferrer noopener" target="_blank">{esc(text)}</a>' if re.fullmatch(r"https://[\x21-\x7e]+", text) else esc(text)


def happened(event):
    """One line of the event log in plain words."""
    name, code, count = event.get("event"), str(event.get("code") or ""), event.get("count")
    if name == "tool":
        words = {"fetch_page": "opened a page", "download_document": "downloaded a file", "download_series": "downloaded a series", "list_links": "looked at more links", "register_source": "remembered a page", "check_archive": "checked the archive",
                 "skip_links": "decided against links", "request_domain_approval": "asked for approval of a site", "report_unsupported": "reported an unsupported source", "finish_collection": "finished"}
        text = f"Agent {words.get(event.get('tool'), event.get('tool'))}: {code.replace('_', ' ')}"
    elif name == "resource":
        text = f"{OUTCOMES.get(event.get('status'), event.get('status'))}" + (f" ({code.replace('_', ' ')})" if code else "")
    elif name == "archived":
        text = f"Saved a file, {size(event.get('bytes'))}"
    elif name == "noted":
        text = f"Noted the address of {plural(whole(count), 'file')} for the Wayback Machine"
    elif name == "page":
        text = f"Read a page with {plural(count, 'link')}"
    elif name == "decision":
        text = f"The model chose {plural(count, 'step')}, {whole(event.get('tokens_in')) + whole(event.get('tokens_out')):,} tokens"
    elif name == "download":
        text = f"Tried a file from the queue: {code.replace('_', ' ')}"
    elif name == "skipped":
        text = f"Skipped a link: {str(event.get('reason')).replace('_', ' ')}"
    elif name == "paused":
        text = f"The plan limit was reached. Waiting {lasting(whole(count))}"
    else:
        text = " ".join(str(event[key]) for key in ("event", "phase", "status", "reason", "category", "code") if event.get(key)).replace("_", " ")
    bad = re.search(r"http_4|http_5|robots|refused|denied|error|failed|quarantin", f"{name} {code} {event.get('status')}")
    return status("warning", text) if bad else esc(text)


def search_text(archive, entry, words):
    for _, relative in archive.texts(entry):
        try:
            with archive.file(relative).open(errors="replace") as stream:
                tail = ""
                while chunk := stream.read(1 << 20):
                    if words in (tail + chunk).casefold():
                        return True
                    tail = chunk[-200:]
        except (OSError, Refused):
            continue
    return False


def file_list(archive, query):
    words, entries, notes = query.get("q", "").strip().casefold()[:200], archive.entries, ""
    for key, field in (("department", "department_id"), ("kind", "classification"), ("type", "format"), ("text", "extraction_status")):
        if query.get(key):
            entries = [entry for entry in entries if entry.get(field) == query[key]]
    if query.get("certainty"):
        entries = [entry for entry in entries if certainty(entry) == query["certainty"]]
    match = re.fullmatch(r"(\d{4})(?:-(\d\d))?", query.get("month", "") or query.get("year", ""))
    if match and 1 <= int(match[2] or 1) <= 12 and int(match[1]):
        first, last = date(int(match[1]), int(match[2] or 1), 1), int(match[2] or 12)
        last = date(int(match[1]), last, calendar.monthrange(int(match[1]), last)[1])
        entries = [entry for entry in entries if (dates := span(entry)) and dates[0] <= last and dates[1] >= first]
    if words:
        names = ("link_label", "source_filename", "source_url", "original_path", "publishing_agency", "date_evidence")
        hits, budget = [], SEARCH_BYTES
        for entry in entries:
            if any(words in str(entry.get(name) or "").casefold() for name in names):
                hits.append(entry)
            elif query.get("inside") and budget > 0:
                budget -= sum(item.get("size") or 0 for item in entry.get("extracted") or [] if isinstance(item, dict)) or entry.get("size") or 0
                if search_text(archive, entry, words):
                    hits.append(entry)
        entries = hits
        if budget <= 0:
            notes = "<p>" + status("warning", "There was too much text to search all of it. Choose a department or year first.") + "</p>"

    def choice(name, label, values, names=None):
        options = "".join(f'<option value="{esc(value)}"{" selected" if query.get(name) == value else ""}>{esc((names or {}).get(value, value))}</option>' for value in sorted(values))
        return f'<label>{label}<select name="{name}"><option value="">all</option>{options}</select></label>'
    known = {key: {str(entry.get(field)) for entry in archive.entries} for key, field in (("department", "department_id"), ("kind", "classification"), ("type", "format"), ("text", "extraction_status"))}
    years = {str(year) for entry in archive.entries if (dates := span(entry)) for year in range(dates[0].year, dates[1].year + 1)}
    form = (f'<form action="/files"><input type="hidden" name="archive" value="{esc(archive.tag)}"><label>Search<input type="search" name="q" value="{esc(query.get("q"))}"></label>'
            f'<label><input type="checkbox" name="inside" value="1"{" checked" if query.get("inside") else ""}> also inside the files</label>'
            + choice("department", "Department", known["department"]) + choice("kind", "Kind", known["kind"], {kind: kind.replace("_", " ") for kind in known["kind"]}) + choice("year", "Year", years) + choice("certainty", "Certainty", {certainty(entry) for entry in archive.entries}) + choice("type", "Type", known["type"])
            + choice("text", "Text", known["text"], {key: f"{text} ({key.replace('_', ' ')})" if key == "native_machine_readable" else text for key, (_, text) in TEXT_STATUS.items()}) + "<button>Show</button></form>")
    page = int(query["page"]) if re.fullmatch(r"\d{1,6}", query.get("page", "")) else 0
    shown, kept = entries[page * ROWS:(page + 1) * ROWS], {key: query.get(key) for key in ("q", "inside", "department", "kind", "year", "month", "certainty", "type", "text")}
    turn = "".join(f'<a href="{archive.link("/files", **kept, page=number)}">{text}</a> ' for number, text, there in ((page - 1, "Previous", page > 0), (page + 1, "Next", (page + 1) * ROWS < len(entries))) if there)
    limits = f' in {esc(query["month"])}. <a href="{archive.link("/files")}">Show all</a>' if query.get("month") else ""
    return "Files", f"<section>{form}</section><section><p>{plural(len(entries), 'file')}{limits}</p>{notes}{file_rows(archive, shown, query.get('q', '') if query.get('inside') else '')}<p>{turn}</p></section>", False


def file_page(archive, query):
    entry = archive.entry(query.get("id", ""))
    label = entry.get("link_label") or entry.get("source_filename") or "Unnamed file"
    kind, text = TEXT_STATUS.get(entry.get("extraction_status"), ("warning", "unknown"))
    scan = entry.get("scan") if isinstance(entry.get("scan"), dict) else {}
    facts = [("Period", period(entry)), ("Certainty", status(CERTAINTY.get(certainty(entry), "warning"), certainty(entry))), ("Clues", clues(entry)),
             ("Path", " &lsaquo; ".join(esc(name) for name in (entry.get("found_through") or [])[:20] if isinstance(name, str)) or "–"), ("Type", f"{esc(entry.get('format'))}, {size(entry.get('size'))}"), ("Kind of record", esc(str(entry.get("classification")).replace("_", " "))),
             ("Text", status(kind, text) + (f' <span class="soft">{esc(entry.get("extraction_detail"))}</span>' if entry.get("extraction_detail") else "")),
             ("Department", esc(entry.get("publishing_agency"))), ("Source", outside(entry.get("source_url"))), ("Found on", outside(entry.get("discovered_on"))),
             ("Saved", f'{when(entry.get("collected_at"))} by <a href="{archive.link("/pull", id=entry.get("run_id"))}">this pull</a>'),
             ("Virus scan", status("good" if scan.get("status") == "clean" else "critical", f"{scan.get('status')}. A clean scan is no guarantee"))]
    try:
        original = archive.file(entry.get("original_path"))
        digest = hashlib.sha256()
        if original.stat().st_size <= 100_000_000:
            with original.open("rb") as stream:
                while chunk := stream.read(1 << 20):
                    digest.update(chunk)
            facts.append(("Checksum", status("good", "the stored file is unchanged") if digest.hexdigest() == entry.get("sha256") else status("critical", "THE STORED FILE DIFFERS from what was saved")))
        button = f'<p><a class="button" href="{archive.link("/download", id=entry.get("version_id"))}">Download original</a> <span class="soft">It comes from a website. Open it with care.</span></p>'
    except (OSError, Refused):
        button = f"<p>{status('critical', 'The original is missing from the archive')}</p>"
    body = button + "<section><dl>" + "".join(f"<dt>{name}</dt><dd>{value}</dd>" for name, value in facts) + "</dl></section>"
    versions = [other for other in archive.of(str(entry.get("department_id"))) if other.get("document_id") == entry.get("document_id")]
    if len(versions) > 1:
        body += "<section><h2>Versions</h2>" + table(("Version", "Saved|", "Size#"), [
            (f'<a href="{archive.link("/file", id=other.get("version_id"))}">{esc(other.get("version"))}</a>' + (" (this one)" if other is entry else ""), when(other.get("collected_at")), size(other.get("size")))
            for other in sorted(versions, key=lambda item: item.get("version") or 0)]) + "</section>"
    texts = archive.texts(entry)
    chosen = int(query["n"]) if re.fullmatch(r"\d{1,4}", query.get("n", "")) and int(query["n"]) < len(texts) else 0
    if texts:
        tabs = " ".join(f'<a href="{archive.link("/file", id=entry.get("version_id"), n=str(number), q=query.get("q"))}">{esc(name)}</a>' if number != chosen else f"<b>{esc(name)}</b>" for number, (name, _) in enumerate(texts))
        body += f"<section><h2>Text</h2><p>{tabs}</p>{preview(archive, entry, texts[chosen][1], chosen, query)}</section>"
    return esc(label), body, False


def preview(archive, entry, relative, chosen, query):
    page = int(query["part"]) if re.fullmatch(r"\d{1,5}", query.get("part", "")) else 0
    try:
        with archive.file(relative).open(errors="replace", newline="") as stream:
            for _ in range(page):
                stream.read(PREVIEW)
            text, more = stream.read(PREVIEW), stream.read(1)
    except (OSError, Refused):
        return status("critical", "the text is missing from the archive")
    links = " ".join(f'<a href="{archive.link("/file", id=entry.get("version_id"), n=str(chosen), q=query.get("q"), part=str(number))}">{name}</a>' for number, name, there in (
        (page - 1, "Earlier part", page), (page + 1, "Next part", more)) if there)
    links = f"<p>{links}</p>" if links else ""
    if relative.endswith(".csv"):
        try:
            rows = list(csv.reader(io.StringIO(text)))
        except csv.Error:
            rows = []
        if rows:
            width = min(40, max(len(row) for row in rows))
            cells = [[highlight(cell, query.get("q")) for cell in (row + [""] * width)[:width]] for row in rows[:1000]]
            note = '<p class="soft">Only the first 1,000 rows of this part are shown.</p>' if len(rows) > 1000 else ""
            return links + note + "<table>" + "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in cells) + "</table>" + links
    return f"{links}<pre>{highlight(text, query.get('q')) or 'empty'}</pre>{links}"


def highlight(text, words):
    words = (words or "").strip()[:200]
    if not words:
        return esc(text)
    parts = re.split(f"({re.escape(words)})", text, flags=re.IGNORECASE)
    return "".join(f"<mark>{esc(part)}</mark>" if number % 2 else esc(part) for number, part in enumerate(parts))


PAGES = {"/": overview, "/status": status_page, "/live": live, "/department": department_page, "/pulls": pull_list, "/pull": pull_page, "/files": file_list, "/file": file_page, "/wayback": wayback}


def render(path, query):
    """(HTTP status, HTML) of a page."""
    try:
        if path not in PAGES:
            raise Refused("no such page")
        archive = current_or(query)
        title, body, refresh = PAGES[path](archive, query)
        code = 200
    except Refused as problem:
        archive, title, body, refresh, code = None, "Not found", f"<section><p>{esc(problem)}</p></section>", False, 404
    return code, layout(path, query, archive, title, body, refresh)


def layout(path, query, archive, title, body, refresh):
    tag = archive.tag if archive else ""
    link = archive.link if archive else (lambda target: target)
    menu = "".join(f'<a href="{link(target)}"{" aria-current=page" if target == path else ""}>{name}</a>' for target, name in (("/", "Overview"), ("/status", "Status"), ("/live", "Live"), ("/pulls", "Pulls"), ("/files", "Files"), ("/wayback", "Wayback Machine")) if target in PAGES)
    aside = f"<p>{status('warning', f'You are looking at the archive set aside as {tag}.')} <a href='/'>Go to the current one</a></p>" if tag else ""
    # A page that updates itself closes what was opened in it, so it can be held.
    held_still = bool(query.get("still"))
    other = html.escape(path + "?" + urlencode({key: value for key, value in {**query, "still": "" if held_still else "1"}.items() if value}))
    again = '<meta http-equiv="refresh" content="10">' if refresh and not held_still else ""
    live = ("" if not refresh else f'<p class="soft">This page is held still. <a href="{other}">Update it every 10 seconds</a></p>' if held_still
            else f'<p class="soft">This page updates itself every 10 seconds. <a href="{other}">Hold it still</a></p>')
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">{again}<title>{title} · Police archive</title>'
                  f'<link rel="stylesheet" href="/style.css"></head><body><header><div><nav><b>Police archive</b>{menu}</nav></div></header><main>{aside}<h1>{title}</h1>{live}{body}'
                  f'<p class="soft">View only. As of {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC.</p></main></body></html>')


# ---------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version, sys_version, timeout = "archival", "", 60

    def do_GET(self):
        # Another website could point its own name at this address and read the answers. Its name would be in this header.
        if urlsplit("//" + self.headers.get("Host", "")).hostname not in ("localhost", "127.0.0.1"):
            return self.answer(403, "text/plain", b"use http://localhost\n")
        address = urlsplit(self.path)
        query = {key: values[-1] for key, values in parse_qs(address.query).items()}
        self.serve(address.path, query)

    do_HEAD = do_GET

    def serve(self, path, query):
        if path == "/style.css":
            return self.answer(200, "text/css", CSS.encode())
        if path == "/download":
            return self.download(query)
        try:
            code, page = render(path, query)
        except Exception as problem:   # such as a manifest in an unexpected form. The page says so, and the server goes on.
            print(f"{path}: {type(problem).__name__}", file=sys.stderr, flush=True)
            code, page = 500, "<!DOCTYPE html><title>Error</title><p>This page could not be built. See: sudo journalctl -u archival-dashboard"
        self.answer(code, "text/html; charset=utf-8", page.encode("utf-8", "replace"))

    def head(self, code, kind, length, **more):
        self.send_response(code)
        for name, value in {"Content-Type": kind, "Content-Length": str(length), "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                            "Cross-Origin-Resource-Policy": "same-origin", "Cross-Origin-Opener-Policy": "same-origin",
                            "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'", **more}.items():
            self.send_header(name, value)
        self.end_headers()

    def answer(self, code, kind, body):
        self.head(code, kind, len(body))
        if self.command != "HEAD":
            self.wfile.write(body)

    def download(self, query):
        try:
            archive = current_or(query)
            path = archive.file(archive.entry(query.get("id", "")).get("original_path"))
            stream = path.open("rb")
        except (Refused, OSError):
            return self.answer(404, "text/plain", b"no such file\n")
        with stream:
            name = re.sub(r"[^A-Za-z0-9._-]", "_", path.name)
            self.head(200, "application/octet-stream", path.stat().st_size, **{"Content-Disposition": f'attachment; filename="{name}"'})
            if self.command != "HEAD":
                shutil.copyfileobj(stream, self.wfile, 1 << 18)

    def log_message(self, *_):
        pass


class Server(ThreadingHTTPServer):
    """Uses a socket that is open already: archival-dashboard.service may not open any, and the usual constructor would try."""

    def __init__(self, listener, handler=Handler):
        BaseServer.__init__(self, listener.getsockname(), handler)
        self.socket = listener


if __name__ == "__main__":
    Server(socket.socket(fileno=3)).serve_forever()   # from archival-dashboard.socket
