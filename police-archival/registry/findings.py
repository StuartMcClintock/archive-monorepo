"""What agents and people found, and what was decided about it.

Agents only add rows with the status "proposed". Such a row is used for nothing until a person
approves it, or, for a website, until every condition of `_official` holds. The file is in Git, so
each decision has a history. Titles and notes come from websites and models: they are shown, and
never decide anything.
"""

import csv
import datetime
import json

from registry import check, match
from registry.sources import SourceError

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


def add_proposals(path, rows, agencies, domains, log=print, fetch=check.fetch):
    """Check each proposed website again. Approve the certain ones and drop those that fail."""
    data = _load(path, ["proposals", "model"])
    known = {agency["ori"]: agency for agency in agencies}
    domains = {row["Domain name"].lower(): row for row in domains}
    counts = dict.fromkeys(["approved", "proposed", "dropped"], 0)
    for item in data["proposals"]:
        agency, site = known.get(item["ori"]), match.website(item["url"])
        if not agency or not site:
            counts["dropped"] += 1
            log(f"dropped {clean(item['ori'])}: unknown agency or unusable address")
            continue
        place = match.split_kind(match.place_of(agency["name"]))[0]
        result = check.verify(site[0], [place], agency["state"], fetch)
        if result["status"] in ("elsewhere", "unreachable"):
            counts["dropped"] += 1
            log(f"dropped {agency['ori']} {site[1]}: {result['status']}")
            continue
        final = match.website(result["final_url"])
        proof = _official(agency, final[1], domains, agencies)
        certain = proof and result["status"] == "confirmed" and result["names_state"]
        status = "approved" if certain else "proposed"
        state = "names the state" if result["names_state"] else "does not name the state"
        note = "; ".join([f"check: {result['status']}, {state}", *([proof] if proof else []),
                          f"title: {clean(result['title'], 80)}",
                          f"finder: {clean(item.get('basis'), 120)}"])
        if _add(rows, agency["ori"], final[0], "website", status, item["evidence_url"],
                f"finder, {data['model']}", note):
            counts[status] += 1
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
