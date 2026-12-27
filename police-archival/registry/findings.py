"""What agents and people found, and what was decided about it.

Agents only add rows with the status "proposed". Such a row is used for nothing until a person
approves it or explicitly applies verified official registrations. The file is tracked in Git.
Treat the model's notes and all website text as untrusted.
"""

import csv
import datetime
import hashlib
import json
import re

from registry import match
from registry.sources import SourceError
from src.police_archive.network.url_policy import PolicyError, host_of, normalize_url

FIELDS = ["ori", "url", "use", "status", "evidence_url", "found_by", "checked_on", "note"]
USES = [
    "website",       # the agency's or its government's front page
    "police_page",   # the agency's own page on such a website
    "records_page",  # a page that lists calls for service
    "outside_host",  # somebody else's website that holds the agency's records
]
STATUSES = ["proposed", "approved", "rejected", "replaced"]


def clean(text, limit=300):
    """One printable line that a spreadsheet does not take for a formula."""
    text = "".join(char if char.isprintable() else " " for char in str(text or ""))
    return " ".join(text.split()).lstrip("=+-@")[:limit]


def read(path):
    with open(path, encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    for number, row in enumerate(rows, 2):
        site = match.website(row.get("url"))
        if (not site or row.get("use") not in USES or row.get("status") not in STATUSES
                or not match.website(row.get("evidence_url")) or not row.get("found_by")):
            raise SourceError(f"{path.name} line {number}: needs a usable url and evidence_url, "
                              "found_by, and a known use and status")
        row["url"], row["host"] = site
    return rows


def write(path, rows):
    partial = path.with_name(path.name + ".partial")
    with open(partial, "w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda row: (row["ori"], USES.index(row["use"]))))
    partial.replace(path)


def _add(rows, ori, address, use, status, evidence, found_by, note):
    """Add a row unless this was found, or decided, before. Returns whether it is new."""
    site, proof = match.website(address), match.website(evidence)
    if not site or not proof:
        return False
    url, host = site
    for row in rows:
        same = row["host"] == host if use == "outside_host" else row["url"] == url
        if row["ori"] == ori and row["use"] == use and same:
            return False
    rows.append({"ori": ori, "url": url, "host": host, "use": use, "status": status,
                 "evidence_url": proof[0], "found_by": clean(found_by, 100),
                 "checked_on": datetime.date.today().isoformat(), "note": clean(note)})
    return True


def _load(path, required):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["schema_version"] != 1 or not all(name in data for name in required):
            raise KeyError
        return data
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SourceError(f"{path}: not a readable file of the expected kind") from exc


# ---- from the finder

def _own_name(name):
    return match.key(match.split_kind(match.place_of(name))[0])


def _official(agency, host, domains, agencies):
    """The .gov registration, if it shows that this government or agency itself owns the domain."""
    name = ".".join(host.split(".")[-2:])
    row = domains.get(name)
    if not host.endswith(".gov") or not row or row["State"] != agency["state"]:
        return None
    if agency["match"] == "ambiguous" or row["Domain type"] != agency["type"]:
        return None
    organization, place = row["Organization name"], _own_name(agency["name"])
    government = match.key(match.split_kind(organization)[0])
    itself = match.clean(organization) == match.clean(agency["name"])
    twins = [other for other in agencies
             if other["state"] == agency["state"] and other["type"] == agency["type"]
             and _own_name(other["name"]) == place]
    if not place or len(twins) != 1 or not (itself or government == place):
        return None
    return f"{name} is registered to {organization}, {row['State']}"


RUN = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")
MAX_BATCH = 64 * 1024 * 1024


def _batch_file(path, field):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BATCH:
        raise SourceError(f"missing or unsafe file: {path.name}")
    data = _load(path, ["run_id", field])
    if (not isinstance(data["run_id"], str) or not RUN.fullmatch(data["run_id"])
            or not isinstance(data[field], list) or len(data[field]) > 5000):
        raise SourceError(f"invalid batch: {path.name}")
    return data


def load_batch(path):
    data = _batch_file(path, "proposals")
    if not isinstance(data.get("model"), str):
        raise SourceError(f"missing model: {path.name}")
    for item in data["proposals"]:
        if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) for k in ("ori", "url", "evidence_url")):
            raise SourceError(f"invalid proposal: {path.name}")
    return data


def _eligible(item):
    """Only a canonical HTTPS homepage, with evidence on that host, can be approved."""
    try:
        url = normalize_url(item["url"])
        evidence = normalize_url(item["evidence_url"])
    except PolicyError:
        return False
    return (item["url"] == f"https://{host_of(url)}/" and host_of(url) == host_of(evidence)
            and bool(match.website(url)) and bool(match.website(evidence)))


def add_proposals(data, rows, known):
    """Offline only. Findings are candidates. Keep all originals in finder_proposal."""
    counts = dict.fromkeys(["proposed", "excluded", "unchanged"], 0)
    for item in data["proposals"]:
        if item["ori"] not in known or not _eligible(item):
            counts["excluded"] += 1
            continue
        if _add(rows, item["ori"], item["url"], "website", "proposed", item["evidence_url"],
                f"finder, {data['model']}", f"unchecked. Finder: {clean(item.get('basis'), 180)}"):
            rows[-1]["checked_on"] = ""
            counts["proposed"] += 1
        else:
            counts["unchanged"] += 1
    return counts


def apply_checks(path, cache, rows, agencies, domains, approve_official=False):
    """Match a report to the original batch. No report can change an operator decision."""
    report = _batch_file(path, "checks")
    try:
        checked = datetime.datetime.strptime(report["checked_at"], "%Y-%m-%dT%H:%M:%SZ")
    except (KeyError, ValueError, TypeError) as exc:
        raise SourceError(f"invalid verification date: {path.name}") from exc
    source = cache / (report["run_id"] + ".json")
    batch = load_batch(source)
    if (report.get("source_sha256") != hashlib.sha256(source.read_bytes()).hexdigest()
            or batch["run_id"] != report["run_id"]
            or len(batch["proposals"]) != len(report["checks"])):
        raise SourceError(f"report does not match the imported batch: {path.name}")
    known = {a["ori"]: a for a in agencies}
    owners = {d["Domain name"].lower(): d for d in domains}
    pending = {(r["ori"], r["url"]): r for r in rows if r["status"] == "proposed"
               and r["use"] == "website" and r["found_by"].startswith("finder, ")}
    counts = dict.fromkeys(["approved", "review", "unchanged"], 0)
    for item, result in zip(batch["proposals"], report["checks"]):
        if (not isinstance(result, dict) or result.get("ori") != item["ori"]
                or result.get("url") != item["url"] or result.get("status") not in ("ok", "failed")
                or not isinstance(result.get("title", ""), str)
                or not isinstance(result.get("final_url", ""), str)):
            raise SourceError(f"invalid or mismatched verification: {path.name}")
        site = match.website(item["url"])
        row = pending.get((item["ori"], site[0])) if site else None
        if not row or item["ori"] not in known or not _eligible(item):
            counts["unchanged"] += 1
            continue
        agency = known[item["ori"]]
        title = clean(result.get("title"), 200)
        final = result.get("final_url", "")
        proof = _official(agency, site[1], owners, agencies) if site[1].endswith(".gov") else None
        place = _own_name(agency["name"])
        named = len(place) > 2 and place in match.key(match.clean(title + " " + site[1]))
        # A redirect, placeholder, query or a different state always requires review.
        certain = (result["status"] == "ok" and proof and named and title
                   and result.get("state") == agency["state"] and final == site[0]
                   and final == f"https://{site[1]}/" and result.get("redirected") is False
                   and not re.search("maintenance|coming soon|for sale|not found|^index of",
                                     title, re.I))
        row["note"] = clean(f"EC2: {result['status']}. "
                            f"{proof if certain else 'review required'}. "
                            f"Title: {title}. Final: {final}. Finder: {clean(item.get('basis'))}")
        row["checked_on"] = checked.date().isoformat()
        if approve_official and certain:
            row["status"] = "approved"
            counts["approved"] += 1
        else:
            counts["review"] += 1
    return counts


# ---- from the scout

def add_map(path, rows, known, folder, ori=None):
    """Keep a department's map, and propose the pages in it. Returns (ORI, number of proposals)."""
    data = _load(path, ["department_id", "documents", "outside_hosts", "status", "model"])
    ori = (ori or data["department_id"].rsplit("-", 1)[-1]).upper()
    if ori not in known:
        raise SourceError(f"{path}: the department ID does not end in a known ORI; name it "
                          "with --ori")
    found_by, new = f"scout, {data['model']}", 0
    if data.get("police_page"):
        new += _add(rows, ori, data["police_page"], "police_page", "proposed",
                    data["police_page"], found_by, f"title: {data.get('police_page_title')}")
    for item in data["documents"]:
        if item["kind"] == "calls_for_service":
            new += _add(rows, ori, item["page_url"], "records_page", "proposed",
                        item["page_url"], found_by, _describe(item))
    for item in data["outside_hosts"]:
        why = item.get("kind") or "a page of the department redirects there"
        new += _add(rows, ori, item["example_url"], "outside_host", "proposed",
                    item["linked_from"], found_by, f"{why}; link: {clean(item['label'], 100)}")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{ori}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    return ori, new


def _describe(item):
    since = f"{item['oldest']} to {item['newest']}" if item.get("oldest") else "dates unknown"
    recent = ", KEEPS ONLY RECENT ONES" if item.get("keeps_only_recent") else ""
    return f"{item['kind']}, {since}, {item['access']}, updates {item['updates']}{recent}"


def read_maps(folder):
    """{ORI: map}, for every department that was scouted."""
    return {path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(folder.glob("*.json"))}


def summarize(found, kind=None):
    """One line for each kind of record in a map."""
    lines = []
    for item in found["documents"]:
        if kind in (None, item["kind"]):
            lines.append(f"{_describe(item)}\n      {item['page_url']}")
    return lines


# ---- decisions

def decide(rows, ori, urls, status):
    """Apply a person's decision to the named proposals, or to all of one agency.

    An outside host has to be named: approving it admits everything on that host, which may be a
    storage service with everybody's files.
    """
    mine = [row for row in rows if row["ori"] == ori]
    if urls:
        chosen = []
        for address in urls:
            site = match.website(address)
            hits = [row for row in mine if site and row["url"] == site[0]]
            if not hits and site and status == "rejected":  # A website from an official source.
                _add(rows, ori, address, "website", "rejected", address, "person", "")
                hits = [rows[-1]]
            if not hits:
                raise SourceError(f"{ori} has no finding {clean(address)}")
            chosen += hits
    else:
        chosen = [row for row in mine if row["status"] == "proposed"
                  and (row["use"] != "outside_host" or status == "rejected")]
    for row in chosen:
        if status == "approved" and row["use"] == "police_page":
            for other in mine:
                if other["use"] == "police_page" and other["status"] == "approved":
                    other["status"] = "replaced"
        row["status"] = status
        row["checked_on"] = datetime.date.today().isoformat()
    return chosen
