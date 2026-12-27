"""What agents and people found, and what was decided about it.

Agents only add rows with the status "proposed". Such a row is used for nothing until a person
approves it, alone or in bulk, or explicitly applies verified official registrations.
The file is tracked in Git. Treat the model's notes and all website text as untrusted.
"""

import csv
import datetime
import hashlib
import json
import re

from registry import match
from registry.sources import SourceError
from src.police_archive.network.url_policy import PolicyError, host_of, normalize_url

FIELDS = ["ori", "url", "use", "status", "evidence_url", "found_by", "checked_on", "result",
          "note"]
USES = [
    "website",       # the agency's or its government's front page
    "police_page",   # the agency's own page on such a website
    "records_page",  # a page that lists calls for service
    "outside_host",  # somebody else's website that holds the agency's records
]
STATUSES = ["proposed", "approved", "rejected", "replaced"]
# What the EC2 check saw, in the order of review. Empty: not checked.
RESULTS = {
    "match": "answers, and names the place and the state",
    "redirect": "leads to another address",
    "unclear": "answers, but does not name the place and the state, or is a placeholder",
    "failed": "no usable answer",
    "": "not checked",
}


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
                or (row.get("result") or "") not in RESULTS
                or not match.website(row.get("evidence_url")) or not row.get("found_by")):
            raise SourceError(f"{path.name} line {number}: needs a usable url and evidence_url, "
                              "found_by, and a known use, status and result")
        row["url"], row["host"] = site
        row["result"] = row.get("result") or ""  # Older files do not have it.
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
                 "checked_on": datetime.date.today().isoformat(), "result": "",
                 "note": clean(note)})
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


def _add_target(rows, item, final, rate, checked_on, model):
    """Propose where a homepage leads, if that is another host. Returns whether it is new."""
    try:
        site = match.website(normalize_url(final))
    except PolicyError:
        return False
    if not site or site[1] == host_of(item["url"]):
        return False
    bare = site[1].removeprefix("www.")
    if any(row["ori"] == item["ori"] and row["use"] == "website" and row["status"] == "rejected"
           and row["host"].removeprefix("www.") == bare for row in rows):
        return False
    if not _add(rows, item["ori"], site[0], "website", "proposed", item["url"],
                f"finder, {model}", f"EC2: {item['url']} leads here"):
        return False
    rows[-1].update(result=rate(site[1]), checked_on=checked_on)
    return True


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
    counts = dict.fromkeys(["approved", "review", "unchanged", "redirect targets added"], 0)
    for item, result in zip(batch["proposals"], report["checks"]):
        if (not isinstance(result, dict) or result.get("ori") != item["ori"]
                or result.get("url") != item["url"] or result.get("status") not in ("ok", "failed")
                or not re.fullmatch("[a-z0-9_]{1,40}", str(result.get("reason", "unknown")))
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
        right_state = result.get("state") == agency["state"]
        placeholder = re.search("maintenance|coming soon|for sale|not found|^index of", title, re.I)

        def rate(host):
            named = len(place) > 2 and place in match.key(match.clean(title + " " + host))
            return "match" if named and title and right_state and not placeholder else "unclear"

        if result["status"] != "ok":
            row["result"], seen = "failed", f"failed, {result.get('reason', 'unknown')}"
        elif final != site[0] or result.get("redirected") is not False:
            row["result"] = seen = "redirect"
            # Lapsed domains often lead to a seller of domains. Those are not worth proposing.
            if right_state and not placeholder:
                counts["redirect targets added"] += _add_target(
                    rows, item, final, rate, checked.date().isoformat(), batch["model"])
        else:
            row["result"] = seen = rate(site[1])
        # Everything but a direct match at a registered domain requires review.
        certain = proof and row["result"] == "match"
        row["note"] = clean(f"EC2: {seen}. "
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
        why = _name(item) if item.get("kind") else "a page of the department redirects there"
        new += _add(rows, ori, item["example_url"], "outside_host", "proposed",
                    item["linked_from"], found_by, f"{why}; link: {clean(item['label'], 100)}")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{ori}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    return ori, new


def _name(item):
    """What the scout called it. Older maps only have a kind."""
    name = clean(item.get("name"), 200)
    return f"calls_for_service: {name}" if item["kind"] == "calls_for_service" and name else (
        name or item["kind"])


def _describe(item):
    since = f"{item['oldest']} to {item['newest']}" if item.get("oldest") else "dates unknown"
    recent = ", KEEPS ONLY RECENT ONES" if item.get("keeps_only_recent") else ""
    return f"{_name(item)}, {since}, {item['access']}, updates {item['updates']}{recent}"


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
            for word, field in (("what", "description"), ("interest", "historical_interest"),
                                ("notes", "notes")):
                if item.get(field):
                    lines[-1] += f"\n      {word}: {clean(item[field], 1500)}"
            if item.get("described_from"):
                lines[-1] += f"\n      described from: {BASES.get(item['described_from'])}"
            for example in item.get("examples") or []:
                roles = "/".join(example.get("roles") or []) or "example"
                lines[-1] += f"\n      {roles}: {clean(example['url'], 2000)}"
            if item.get("archive_gap"):
                lines[-1] += (f"\n      missing from web archives: {item['archive_gap']}. "
                              f"{clean(item.get('archive_gap_reason'), 600)}")
    return lines


# What the scout's description of a series rests on.
BASES = {"file": "a file it read", "scanned_file": "a scan it read, so expect misread words",
         "page": "records on the page", "link": "the link and the page only"}
SERIES = ["ori", "state", "agency", "kind", "name", "description", "historical_interest",
          "described_from", "archive_gap", "archive_gap_reason", "access", "updates",
          "keeps_only_recent", "oldest", "newest", "page_title", "page_url", "example_url",
          "example_label", "example_file", "oldest_url", "newest_url", "other_urls", "notes",
          "other_descriptions"]


def _examples(item):
    """The example links by role. Whatever has no role, or a second one, is under other_urls."""
    row, left = {}, []
    for example in item.get("examples") or []:
        used = False
        # Older maps have no roles, and only typical links.
        for role in example.get("roles") or (["typical"] if not row else []):
            field = "example_url" if role == "typical" else f"{role}_url"
            if field not in row:
                row[field], used = example["url"], True
                if role == "typical":
                    row["example_label"] = example.get("label")
                    row["example_file"] = _file(example.get("file"))
        if not used:
            left.append(example["url"])
    if "example_url" not in row and item.get("examples"):  # Always something to click on.
        first = item["examples"][0]
        row.update(example_url=first["url"], example_label=first.get("label"),
                   example_file=_file(first.get("file")))
    return {**row, "other_urls": " ".join(left)}


def _file(file):
    if not file:
        return "not opened"
    if not file.get("read"):
        return f"not readable: {file.get('problem')}"
    return f"read, {file.get('format')}, {file.get('detail') or 'no details'}"


def series(ori, agency, found):
    """A row for each series of records in a map, also on outside hosts, to classify them."""
    for item in found["documents"] + [host for host in found["outside_hosts"] if host.get("kind")]:
        row = _examples(item)
        row["other_descriptions"] = " | ".join(item.get("other_descriptions") or [])
        if "example_url" in item:  # On an outside host, which the scout did not open.
            row = {"page_url": item["linked_from"], "example_url": item["example_url"],
                   "example_label": item["label"], "access": "outside host, not opened"}
        row = {**item, **row, "ori": ori, "state": agency["state"], "agency": agency["name"]}
        yield {field: clean(row.get(field), 8000) for field in SERIES}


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
    _settle(mine, chosen, status)
    return chosen


def approve_all(rows, oris, result=None):
    """Approve every open proposal of these agencies, unseen. The notes say so.

    Outside hosts are left out, as in `decide`. Returns (approved rows, outside hosts left).
    """
    agencies, chosen, outside = {}, [], 0
    for row in rows:
        if row["ori"] in oris:
            agencies.setdefault(row["ori"], []).append(row)
    for mine in agencies.values():
        open_ = [row for row in mine if row["status"] == "proposed"
                 and result in (None, row["result"])]
        picked = [row for row in open_ if row["use"] != "outside_host"]
        outside += len(open_) - len(picked)
        _settle(mine, picked, "approved")
        for row in picked:
            row["note"] = clean(f"Approved in bulk. {row['note']}")
        chosen += picked
    return chosen, outside


def _settle(mine, chosen, status):
    for row in chosen:
        if status == "approved" and row["use"] == "police_page":
            for other in mine:
                if other["use"] == "police_page" and other["status"] == "approved":
                    other["status"] = "replaced"
        row["status"] = status
        row["checked_on"] = datetime.date.today().isoformat()
