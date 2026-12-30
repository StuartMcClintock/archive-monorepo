"""A view-only website for the police archive, opened with ./infra dashboard. It changes nothing and starts no program.

archival-dashboard.service runs it without rights, without a network, and with a read-only view of the police folder only. Names, labels and
text come from websites and are not trusted: everything is escaped, no page has scripts, and originals are only ever sent as downloads.
"""
import calendar
import csv
import hashlib
import html
import io
import json
import re
import shutil
import socket
import sys
import time
from collections import Counter
from datetime import date, datetime, timezone
from functools import cached_property
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import BaseServer
from urllib.parse import parse_qs, quote, urlencode, urlsplit

sys.path.insert(0, "/usr/local/lib/archival")
from archive_data import PULL, TAG, _objects, _read, measure, pulls  # noqa: E402
from host_core import Refused, current_limit, parse_settings, printable  # noqa: E402

BASE = Path("/srv/archival/police")
SETTINGS, DEADLINE, UPTIME = Path("/etc/archival/host.env"), Path("/run/archival/deadline"), Path("/proc/uptime")
ROWS = 200                      # files per page
LOGS = {"calls_for_service_log", "dispatch_log", "cad_records", "calls_for_service_dataset", "combined_incident_call_log", "incident_log", "citation_log"}   # the police application's "calls"
PREVIEW = 200_000               # characters of text per page
SEARCH_BYTES = 300_000_000      # of extracted text read for one search
QUIET_MINUTES = 10              # a pull without news for this long has probably ended without finishing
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
class Archive:
    """The current police archive, or one that was set aside."""

    def __init__(self, tag=""):
        if tag and not re.fullmatch(TAG, tag):
            raise Refused("no such archive")
        self.tag = tag
        self.root = BASE / "previous" / tag / "archive" if tag else BASE / "archive"
        if not self.root.is_dir():
            raise Refused("no such archive")

    @cached_property
    def entries(self):
        """Read only when a page needs them: they are many megabytes, and the live page is built every 10 seconds."""
        found = [entry for path in sorted(self.root.glob("US/*/*/*/manifest.jsonl")) for entry in _objects(_read(path, self.root))]
        return sorted(found, key=lambda entry: (span(entry) or (date.max, date.max), str(entry.get("link_label"))))

    def link(self, path, **query):
        query = {key: value for key, value in {"archive": self.tag, **query}.items() if value}
        return html.escape(path + ("?" + urlencode(query) if query else ""))

    def file(self, relative):
        """A path inside this archive. Links that lead out of it are refused."""
        try:
            path = (self.root / str(relative)).resolve(strict=True)
        except (OSError, ValueError):
            raise Refused("the file is missing from the archive") from None
        if not path.is_relative_to(self.root.resolve()) or not path.is_file():
            raise Refused("the file is missing from the archive")
        return path

    def entry(self, version):
        for entry in self.entries:
            if entry.get("version_id") == version:
                return entry
        raise Refused("no such file")

    def texts(self, entry):
        """(name, path) of everything readable: what was extracted, or the original if it is plain text already."""
        found = [str(item.get("path")) for item in entry.get("extracted") or [] if isinstance(item, dict)]
        if not found and entry.get("extraction_status") == "native_machine_readable":
            found = [str(entry.get("original_path"))]
        return [(path.rsplit("/", 1)[-1], path) for path in found]

    def pull(self, name):
        if not re.fullmatch(PULL, name) or not (self.root / "runs" / name).is_dir():
            raise Refused("no such pull")
        folder = self.root / "runs" / name

        def load(path):
            try:
                value = json.loads(_read(path, self.root))
            except ValueError:
                value = None
            return value if isinstance(value, dict) else {}
        results = [load(path) for path in sorted((folder / "department-results").glob("*.json"))]
        events = [(path.stem, event) for path in sorted((folder / "logs").glob("*.jsonl")) for event in _objects(_read(path, self.root)) if event.get("event") != "phase"]
        return load(folder / "summary.json"), results, sorted(events, key=lambda item: str(item[1].get("at")))

    def state(self, name, summary):
        """(kind, text) for a pull."""
        if summary.get("status") == "finished":
            failed = [item for item in (summary.get("departments") or {}).values() if isinstance(item, dict) and item.get("status") == "failed"]
            return ("critical", "failed") if failed else ("good", "finished")
        try:
            latest = max(path.stat().st_mtime for path in (self.root / "runs" / name).rglob("*"))
        except (OSError, ValueError):
            latest = 0
        if time.time() - latest < QUIET_MINUTES * 60:
            return "good", "running"
        # While it waits for a plan limit to reset, nothing is written for hours.
        waits = any(paused_until(events) + QUIET_MINUTES * 60 > time.time() for events in self.logs(name).values())
        return ("good", "running") if waits else ("warning", "ended without finishing")

    def logs(self, name):
        """The events of each department that has started, by its ID."""
        return {path.stem: list(_objects(_read(path, self.root))) for path in sorted((self.root / "runs" / name / "logs").glob("*.jsonl"))}

    def queued(self, department):
        """How many files wait in the queue of a department."""
        for path in self.root.glob("US/*/*/queue.json"):
            if path.parent.name == department:
                try:
                    files = json.loads(_read(path, self.root))["files"]
                except (ValueError, KeyError, TypeError):
                    return 0
                return len(files) if isinstance(files, (list, dict)) else 0
        return 0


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
        summary, _, _ = archive.pull(pull["id"])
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


def host_tiles():
    tiles = []
    try:
        usage = shutil.disk_usage(BASE)
        tiles.append((f"Free of {size(usage.total)} for archives", size(usage.free)))
    except OSError:
        pass
    try:
        extended = DEADLINE.read_text() if DEADLINE.exists() else None
        left = max(0, int(current_limit(extended, parse_settings(SETTINGS.read_text())) - float(UPTIME.read_text().split()[0]))) // 60
        tiles.append(("Until the automatic stop", f"{left // 60} h {left % 60} min"))
    except (OSError, ValueError, KeyError, Refused):
        pass
    return tiles


def tiles(items):
    return '<div class="tiles">' + "".join(f"<div><span>{esc(label)}</span><strong>{esc(value)}</strong></div>" for label, value in items) + "</div>"


# ---------------------------------------------------------------- pages. Each returns (title, HTML, refresh or not)
def overview(archive, _query):
    found = pulls(archive.root)
    total = sum(entry["size"] for entry in archive.entries if isinstance(entry.get("size"), int))
    body = tiles([("Files saved", len(archive.entries)), ("Their size", size(total)), ("Pulls", len(found)), *host_tiles()])
    body += f"<section><h2>Latest pulls</h2>{pull_rows(archive, found[-5:])}</section>"
    departments = {}
    for entry in archive.entries:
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
    if phase == "seed" and any(path.parent.name == department for path in archive.root.glob("US/*/*/memory.json")):
        return "Reopening pages it knows, to look for new links", False, left
    return *PHASES.get(phase, ("Starting", False)), left


def live(archive, query):
    """What each department of the latest pull is doing. It reads the logs only, not the manifests."""
    found = pulls(archive.root)
    if not found:
        return "Live", '<section><p class="soft">No pull yet.</p></section>', False
    name = found[-1]["id"]
    summary, _, _ = archive.pull(name)
    kind, state = archive.state(name, summary)
    running, now, logs = state == "running", time.time(), archive.logs(name)
    active, ended, tokens, recent, saved = [], [], 0, 0, 0
    for department, events in logs.items():
        used = files = 0
        for event in events:
            spent = whole(event.get("tokens_in")) + whole(event.get("tokens_out"))
            used += spent
            files += event.get("event") == "archived"
            if spent and now - moment(event.get("at")) < 600:
                recent += spent
        tokens, saved = tokens + used, saved + files
        first, last = (moment(events[0].get("at")), moment(events[-1].get("at"))) if events else (now, now)
        end = next((event for event in reversed(events) if event.get("event") == "job_finished"), None)
        if end or not running:
            result = status(*ENDS.get(str(end.get("reason")), ("warning", str(end.get("reason")).replace("_", " ")))) if end else status("critical", "cut off")
            ended.append((last, (esc(department), result, files, f"{used:,}", lasting(last - first), archive.queued(department))))
            continue
        text, model, left = doing(archive, department, events)
        quiet = now - max(last, paused_until(events))
        news = next((event for event in reversed(events) if event.get("event") != "phase"), {})
        age = "waiting" if quiet < 0 else "just now" if quiet < 60 else f"{lasting(quiet)} ago"
        active.append((not model, text, (esc(department), esc(text), status("good", "yes") if model else "no", files, left, f"{used:,}", lasting(now - first),
                                         f"{happened(news)}<br>{outside(news.get('url'))}" if news.get("url") else happened(news), status("warning", age) if quiet > QUIET_MINUTES * 60 else age)))
    requested = summary.get("departments_requested")
    requested = [str(item) for item in requested] if isinstance(requested, list) else []
    waiting = [department for department in requested if department not in logs]
    total = max(len(requested), len(logs))
    body = f'<p>{status(kind, state)} <a href="{archive.link("/pull", id=name)}">Pull of {pull_time(name)}</a></p>'
    if not running:
        body += '<p class="soft">Nothing is being collected now. This is the latest pull.</p>'
    body += tiles([("Departments ended", f"{len(ended)} of {total}"), ("Files saved", f"{saved:,}"), ("Model tokens used", f"{tokens:,}"), ("Tokens in the last 10 minutes", f"{recent:,}"), *host_tiles()])
    if running:
        active.sort(key=lambda item: item[:2])
        body += "<section><h2>Working now</h2>" + table(("Department", "What it is doing", "Uses credits|", "Saved#", "In queue#", "Tokens#", "Time|", "Latest event", "When|"), [row for _, _, row in active], "No department at this moment.") + "</section>"
        if waiting:
            body += f'<section><h2>Not started yet: {len(waiting)}</h2><p>{", ".join(esc(department) for department in waiting)}</p></section>'
    if ended:
        ended.sort(key=lambda item: item[0], reverse=True)
        body += "<section><h2>Ended</h2>" + table(("Department", "Result", "Saved#", "Tokens#", "Time|", "Left in queue#"), [row for _, row in ended]) + "</section>"
    if waiting and not running:
        body += f'<section><h2>Never started: {len(waiting)}</h2><p>{", ".join(esc(department) for department in waiting)}</p></section>'
    return "Live", body, running


def pull_list(archive, _query):
    return "Pulls", f"<section>{pull_rows(archive, pulls(archive.root))}</section>", False


def pull_page(archive, query):
    name = query.get("id", "")
    summary, results, events = archive.pull(name)
    kind, state = archive.state(name, summary)
    entries = [entry for entry in archive.entries if entry.get("run_id") == name]
    totals = summary.get("totals") if isinstance(summary.get("totals"), dict) else {}
    body = f'<p>{status(kind, state)} <span class="soft">{esc(name)}</span></p>'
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
                 "request_domain_approval": "asked for approval of a site", "report_unsupported": "reported an unsupported source", "finish_collection": "finished"}
        text = f"Agent {words.get(event.get('tool'), event.get('tool'))}: {code.replace('_', ' ')}"
    elif name == "resource":
        text = f"{OUTCOMES.get(event.get('status'), event.get('status'))}" + (f" ({code.replace('_', ' ')})" if code else "")
    elif name == "archived":
        text = f"Saved a file, {size(event.get('bytes'))}"
    elif name == "page":
        text = f"Read a page with {plural(count, 'link')}"
    elif name == "decision":
        text = f"The model chose {plural(count, 'step')}, {whole(event.get('tokens_in')) + whole(event.get('tokens_out')):,} tokens"
    elif name == "download":
        text = f"Tried a file from the queue: {code.replace('_', ' ')}"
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
    versions = [other for other in archive.entries if other.get("document_id") == entry.get("document_id")]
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


PAGES = {"/": overview, "/live": live, "/pulls": pull_list, "/pull": pull_page, "/files": file_list, "/file": file_page}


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
    tag = archive.tag if archive else ""
    link = archive.link if archive else (lambda target: target)
    menu = "".join(f'<a href="{link(target)}"{" aria-current=page" if target == path else ""}>{name}</a>' for target, name in (("/", "Overview"), ("/live", "Live"), ("/pulls", "Pulls"), ("/files", "Files")))
    aside = f"<p>{status('warning', f'You are looking at the archive set aside as {tag}.')} <a href='/'>Go to the current one</a></p>" if tag else ""
    again = '<meta http-equiv="refresh" content="10">' if refresh else ""
    live = '<p class="soft">This page updates itself every 10 seconds.</p>' if refresh else ""
    return code, (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">{again}<title>{title} · Police archive</title>'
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
        if address.path == "/style.css":
            return self.answer(200, "text/css", CSS.encode())
        if address.path == "/download":
            return self.download(query)
        try:
            code, page = render(address.path, query)
        except Exception as problem:   # such as a manifest in an unexpected form. The page says so, and the server goes on.
            print(f"{address.path}: {type(problem).__name__}", file=sys.stderr, flush=True)
            code, page = 500, "<!DOCTYPE html><title>Error</title><p>This page could not be built. See: sudo journalctl -u archival-dashboard"
        self.answer(code, "text/html; charset=utf-8", page.encode("utf-8", "replace"))

    do_HEAD = do_GET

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

    def __init__(self, listener):
        BaseServer.__init__(self, listener.getsockname(), Handler)
        self.socket = listener


if __name__ == "__main__":
    Server(socket.socket(fileno=3)).serve_forever()   # from archival-dashboard.socket
