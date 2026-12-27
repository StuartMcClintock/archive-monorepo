"""Build data/registry.sqlite from the downloaded files, and read it."""

import json
import os
import random
import re
import sqlite3
from pathlib import Path

from registry import check, findings, match, sources

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("POLICE_REGISTRY_DIR", ROOT / "data" / "registry"))
FINDINGS = Path(__file__).with_name("findings.csv")
MAPS = DATA / "maps"  # What the scout left for each agency, by ORI.

CHECKS = "website_checks.json"
# Check results, best first. "unconfirmed" answers, but its title does not name the place.
USABLE = ["confirmed", "unchecked", "refused", "unconfirmed"]
UNUSABLE = ["elsewhere", "unreachable"]

SCHEMA = """
CREATE TABLE source (file TEXT PRIMARY KEY, url TEXT, retrieved_at TEXT, sha256 TEXT);
CREATE TABLE agency (
  ori TEXT PRIMARY KEY,           -- the FBI's permanent agency ID
  name TEXT NOT NULL, state TEXT NOT NULL, type TEXT NOT NULL, counties TEXT,
  latitude REAL, longitude REAL,
  match TEXT NOT NULL,            -- matched, likely, ambiguous or none
  note TEXT,
  census_id TEXT, government TEXT, city TEXT, population INTEGER
);
CREATE TABLE website (
  ori TEXT NOT NULL REFERENCES agency, rank INTEGER NOT NULL,
  url TEXT NOT NULL,              -- where the listed address leads, once checked
  host TEXT NOT NULL, listed_url TEXT NOT NULL,
  source TEXT NOT NULL,           -- curated, dotgov_agency, census or dotgov_government
  certainty TEXT NOT NULL,        -- curated, matched, likely or shared_host
  evidence TEXT,
  check_status TEXT NOT NULL,     -- see USABLE and UNUSABLE
  checked_on TEXT, title TEXT,
  PRIMARY KEY (ori, rank)
);
CREATE TABLE finder_proposal (
  run_id TEXT NOT NULL, position INTEGER NOT NULL, ori TEXT NOT NULL, url TEXT NOT NULL,
  evidence_url TEXT NOT NULL, model TEXT NOT NULL, PRIMARY KEY (run_id, position)
);
CREATE TABLE finding (           -- registry/findings.csv: see findings.py
  ori TEXT NOT NULL REFERENCES agency, url TEXT NOT NULL, host TEXT NOT NULL, use TEXT NOT NULL,
  status TEXT NOT NULL, evidence_url TEXT NOT NULL, found_by TEXT NOT NULL, checked_on TEXT,
  result TEXT NOT NULL, note TEXT
);
CREATE INDEX finding_ori ON finding (ori);
CREATE VIEW agencies AS
  SELECT a.*, (SELECT url FROM finding f WHERE f.ori = a.ori AND f.use = 'police_page'
    AND f.status = 'approved') AS police_page,
    w.url AS website, w.source AS website_source, w.certainty AS website_certainty,
    w.check_status AS website_check
  FROM agency a LEFT JOIN website w ON w.ori = a.ori AND w.rank = 1
    AND w.check_status NOT IN ('elsewhere', 'unreachable');
"""


def _ranked(sites, checks):
    """Apply check results, drop repeats of one site, and put the most trustworthy first."""
    ranked = {}
    for site in sites:
        site = {"evidence": None, "check_status": "unchecked", "checked_on": None, "title": None,
                "listed_url": site["url"], **site}
        result = checks.get(site["url"])
        if result and site["source"] != "curated":
            site.update(check_status=result["status"], checked_on=result["checked_on"],
                        title=result["title"])
            if result["final_url"]:
                site["url"], site["host"] = match.website(result["final_url"])
        ranked.setdefault(site["host"].removeprefix("www."), site)
    order = USABLE + UNUSABLE
    return sorted(ranked.values(), key=lambda site: (
        site["source"] != "curated", order.index(site["check_status"]),
        site["certainty"] == "shared_host"))


def _approved_check(row):
    """An approval says that a website is official, not that it answered."""
    if not row["result"]:
        return "unchecked" if row["found_by"].startswith("finder, ") else "confirmed"
    return "confirmed" if row["result"] == "match" else "unconfirmed"


def check_websites(folder=DATA, state=None, limit=200, again=False, log=print):
    """Check the listed websites of the largest agencies, then rebuild with the results."""
    registry = Registry(folder)
    rows = registry.rows(
        "SELECT w.listed_url, a.name, a.government FROM agency a JOIN website w USING (ori) "
        "WHERE w.source <> 'curated' AND (? OR w.check_status = 'unchecked') "
        "AND (? IS NULL OR a.state = ?) ORDER BY a.population DESC NULLS LAST, a.ori",
        [again, state, state])
    registry.close()
    places = {}
    for row in rows:
        names = {match.split_kind(match.place_of(row["name"]))[0]}
        if row["government"]:
            names.add(match.split_kind(row["government"])[0])
        if row["listed_url"] in places or len(places) < limit:
            places.setdefault(row["listed_url"], set()).update(names)
    check.run(list(places.items()), folder / CHECKS, log)
    build(folder, log=log)


def build(folder=DATA, findings_path=FINDINGS, refresh=False, log=print, *, offline=False):
    """Rebuild the database. The old one is replaced only if everything succeeds."""
    records = sources.download(folder / "raw", refresh, log, offline=offline)
    agencies = sources.read_agencies(folder / "raw")
    units = sources.read_governments(folder / "raw")
    domains = sources.read_domains(folder / "raw")
    found = findings.read(findings_path)
    unknown = {row["ori"] for row in found} - set(agencies)
    if unknown:
        raise sources.SourceError(f"{findings_path.name}: unknown ORI {', '.join(sorted(unknown))}")

    checks = json.loads((folder / CHECKS).read_text()) if (folder / CHECKS).exists() else {}

    partial = folder / "registry.sqlite.partial"
    partial.unlink(missing_ok=True)
    database = sqlite3.connect(partial)
    try:
        with database:
            database.executescript(SCHEMA)
            database.executemany(
                "INSERT INTO source VALUES (:file, :url, :retrieved_at, :sha256)", records)
            database.executemany(
                "INSERT INTO finding VALUES (:ori, :url, :host, :use, :status, :evidence_url, "
                ":found_by, :checked_on, :result, :note)", found)
            # Preserve even ineligible guesses without making them usable websites.
            for path in sorted((folder / "finder").glob("*.json")):
                batch = findings.load_batch(path)
                database.executemany("INSERT INTO finder_proposal VALUES (?,?,?,?,?,?)", (
                    (batch["run_id"], i, item["ori"], item["url"], item["evidence_url"],
                     batch["model"]) for i, item in enumerate(batch["proposals"])))
            decided = {}
            for row in found:
                decided.setdefault(row["ori"], []).append(row)
            for agency, certainty, unit, note, sites in match.link(agencies, units, domains):
                unit = unit or {}
                database.execute(
                    "INSERT INTO agency VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (agency["ori"], agency["agency_name"], agency["state_abbr"],
                     agency["agency_type_name"], agency["counties"], agency.get("latitude"),
                     agency.get("longitude"), certainty, note, unit.get("CENSUS_ID_PID6"),
                     unit.get("UNIT_NAME"), unit.get("CITY"), int(unit.get("POPULATION") or 0)
                     or None))
                mine = [row for row in decided.get(agency["ori"], ()) if row["use"] == "website"]
                refused = {row["host"].removeprefix("www.") for row in mine
                           if row["status"] == "rejected"}
                # Proposals are left out: until somebody approves one, it is not a website.
                # The best one first, because only the first of two www spellings is kept.
                sites = sorted((
                    {"url": row["url"], "host": row["host"], "source": "curated",
                     "certainty": "curated", "evidence": row["evidence_url"],
                     "checked_on": row["checked_on"], "check_status": _approved_check(row)}
                    for row in mine if row["status"] == "approved"),
                    key=lambda site: USABLE.index(site["check_status"])) + [
                    site for site in sites if site["host"].removeprefix("www.") not in refused]
                for rank, site in enumerate(_ranked(sites, checks), 1):
                    database.execute(
                        "INSERT INTO website VALUES (:ori, :rank, :url, :host, :listed_url, "
                        ":source, :certainty, :evidence, :check_status, :checked_on, :title)",
                        {"ori": agency["ori"], "rank": rank, **site})
    finally:
        database.close()
    partial.replace(folder / "registry.sqlite")


class Registry:
    """Read-only queries."""

    def __init__(self, folder=DATA):
        path = folder / "registry.sqlite"
        if not path.exists():
            raise sources.SourceError("no registry yet: run `python3 -m registry update`")
        self.database = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        self.database.row_factory = sqlite3.Row

    def close(self):
        self.database.close()

    def rows(self, sql, values=()):
        return [dict(row) for row in self.database.execute(sql, values)]

    def search(self, text="", state=None, type_=None, has_website=None, limit=50):
        """Agencies, largest population first."""
        where, values = ["name LIKE ?"], [f"%{text}%"]
        if state:
            where.append("state = ?")
            values.append(state.upper())
        if type_:
            where.append("type = ?")
            values.append(type_)
        if has_website is not None:
            where.append(f"website IS {'NOT ' if has_website else ''}NULL")
        return self.rows(f"SELECT * FROM agencies WHERE {' AND '.join(where)} "
                         "ORDER BY population DESC NULLS LAST, name, ori LIMIT ?", [*values, limit])

    def get(self, ori):
        found = self.rows("SELECT * FROM agency WHERE ori = ?", [ori.upper()])
        if not found:
            raise sources.SourceError(f"unknown ORI: {ori}")
        sites = self.rows("SELECT * FROM website WHERE ori = ? ORDER BY rank", [ori.upper()])
        return found[0], sites

    def findings(self, ori=None, status=None, state=None, result=None):
        return self.rows(
            "SELECT f.*, a.name, a.state FROM finding f JOIN agency a USING (ori) "
            "WHERE (?1 IS NULL OR f.ori = ?1) AND (?2 IS NULL OR f.status = ?2) "
            "AND (?3 IS NULL OR a.state = ?3) AND (?4 IS NULL OR f.result = ?4) "
            "ORDER BY a.population DESC NULLS LAST, f.ori, f.use DESC",
            [ori, status, state, result])

    def missing(self, state=None, limit=50):
        """The largest city and county agencies without a usable website or an open proposal."""
        rows = self.rows(
            "SELECT * FROM agencies a WHERE type IN ('City', 'County') AND website IS NULL "
            "AND (?1 IS NULL OR state = ?1) AND NOT EXISTS (SELECT 1 FROM finding f "
            "WHERE f.ori = a.ori AND f.use = 'website' AND f.status = 'proposed') "
            "ORDER BY population DESC NULLS LAST, ori LIMIT ?2", [state, limit])
        return {"schema_version": 1, "agencies": [
            {"ori": row["ori"], "name": row["name"], "type": row["type"],
             "place": match.split_kind(match.place_of(row["name"]))[0],
             "counties": row["counties"], "state": row["state"],
             "rejected_hosts": [found["host"] for found in self.findings(row["ori"], "rejected")
                                if found["use"] == "website"]}
            for row in rows]}

    def coverage(self):
        return self.rows(
            "SELECT type, count(*) AS agencies, count(website) AS with_website, "
            "sum(website_certainty IN ('curated', 'matched')) AS well_matched, "
            "sum(website_check = 'confirmed') AS confirmed, "
            "sum(match = 'ambiguous') AS ambiguous "
            "FROM agencies GROUP BY type ORDER BY agencies DESC")


# For `sample`: the smallest population, and the shares of cities and counties. Large agencies get
# far more than their share, because they publish more kinds of records and there are few of them.
STRATA = [(250_000, 10, 7), (50_000, 15, 10), (10_000, 15, 10), (0, 20, 13)]


def sample(registry, count, include=(), skip=(), seed=1):
    """ORIs of agencies with a confirmed website: varied in size, type and state, in mixed order.

    `include` comes first. The same registry, `skip` and seed give the same answer.
    """
    pools = {}
    for row in registry.rows(
            "SELECT ori, state, type, population, website FROM agencies WHERE type IN "
            "('City', 'County') AND website_check = 'confirmed' AND population IS NOT NULL "
            "AND website_certainty IN ('curated', 'matched') ORDER BY ori"):
        size = next(low for low, *_ in STRATA if row["population"] >= low)
        pools.setdefault((size, row["type"]), []).append(row)
    shuffled = random.Random(seed)
    include = [registry.get(ori)[0]["ori"] for ori in include]
    chosen, used, hosts = [], {*skip, *include}, set()
    queues = {}
    for key, rows in sorted(pools.items()):
        shuffled.shuffle(rows)
        # The first agency of every state, then the second of every state, and so on.
        seen = {}
        for row in rows:
            seen[row["state"]] = row["turn"] = seen.get(row["state"], 0) + 1
        queues[key] = iter(sorted(rows, key=lambda row: row["turn"]))
    shares = {(low, kind): share for low, city, county in STRATA
              for kind, share in (("City", city), ("County", county))}
    taken = dict.fromkeys(queues, 0)
    while queues and len(chosen) + len(include) < count:
        key = min(queues, key=lambda key: (taken[key] / shares[key], key))
        for row in queues[key]:
            host = match.website(row["website"])[1].removeprefix("www.")
            if row["ori"] not in used and host not in hosts:  # One website is read only once.
                hosts.add(host)
                chosen.append(row["ori"])
                taken[key] += 1
                break
        else:
            del queues[key]  # All of them are taken. The others fill the gap.
    shuffled.shuffle(chosen)  # So that a part of the list is varied, too.
    return (include + chosen)[:count]


def draft(agency, sites, found=()):
    """An entry for config/departments.yaml, for a person to review. JSON strings are valid YAML.

    `found` are the agency's findings. Only approved ones are used.
    """
    usable = [site for site in sites if site["check_status"] in USABLE]
    if not usable:
        raise sources.SourceError(f"{agency['ori']} has no usable website")
    # The agency's own site and its government's best one. Governments also own domains for zoos
    # and alerts, which are not worth approving.
    own = [site for site in usable if site["source"] in ("curated", "dotgov_agency")]
    sites = own + [site for site in usable if site not in own][:1]
    slug = re.sub(r"[^a-z0-9]+", "-", agency["name"].split(",")[0].lower().replace("'", ""))
    slug = slug.replace("police-department", "pd").replace("sheriffs-office", "so").strip("-")
    hosts = []
    for site in sites:
        bare = site["host"].removeprefix("www.")
        # Only a plain domain has a www twin: not "police.example.gov".
        hosts += [site["host"]] + ([bare, "www." + bare] if bare.count(".") == 1 else [])
    approved = {use: [row for row in found if row["use"] == use and row["status"] == "approved"]
                for use in findings.USES}
    pages = approved["records_page"] + approved["police_page"]
    hosts = list(dict.fromkeys(hosts + [page["host"] for page in pages]))
    outside = [row for row in approved["outside_host"] if row["host"] not in hosts
               and match.website(row["evidence_url"])[1] in hosts]
    seeds = list(dict.fromkeys(row["url"] for row in [*pages, *sites]))
    kind = {"City": "municipal_police", "County": "county_agency"}.get(agency["type"], "other")
    city = agency["city"] or agency["name"]
    lines = [f"  # Registry match: {agency['match']}, {agency['government'] or 'no government'}."]
    lines += [f"  # {s['host']}: {s['source']}, {s['certainty']}, "
              f"check: {s['check_status']}"
              + (f", page title {json.dumps(s['title'])}" if s["title"] else "") + "."
              for s in sites]
    lines += ["  # Confirm that each host is official, then remove any that is not.",
              f"  - id: {slug[:50].strip('-')}-{agency['ori'].lower()}",
              f"    name: {json.dumps(agency['name'])}",
              f"    city: {json.dumps(city.title())}",
              f"    state: {json.dumps(agency['state'])}",
              f"    agency_type: {kind}", "    seed_urls:"]
    lines += [f"      - {json.dumps(url)}" for url in seeds]
    lines += ["    approved_hosts:"] + [f"      - {json.dumps(host)}" for host in hosts]
    if outside:
        lines.append("    third_party_hosts:")
    for row in outside:
        lines += [f"      - host: {json.dumps(row['host'])}",
                  f"        linked_from: {json.dumps(match.website(row['evidence_url'])[0])}"]
    return "\n".join(lines)
