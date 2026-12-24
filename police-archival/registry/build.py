"""Build data/registry.sqlite from the downloaded files, and read it."""

import csv
import json
import os
import re
import sqlite3
from pathlib import Path

from registry import check, match, sources

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("POLICE_REGISTRY_DIR", ROOT / "data" / "registry"))
CURATED = Path(__file__).with_name("curated_websites.csv")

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
CREATE VIEW agencies AS
  SELECT a.*, w.url AS website, w.source AS website_source, w.certainty AS website_certainty,
    w.check_status AS website_check
  FROM agency a LEFT JOIN website w ON w.ori = a.ori AND w.rank = 1
    AND w.check_status NOT IN ('elsewhere', 'unreachable');
"""


def read_curated(path):
    """Websites that a person or an agent found, with the page that proves each one."""
    curated = {}
    with open(path, encoding="utf-8", newline="") as stream:
        for number, row in enumerate(csv.DictReader(stream), 2):
            site = match.website(row["url"])
            if not site or not match.website(row["evidence_url"]) or not row["found_by"]:
                raise sources.SourceError(
                    f"{path.name} line {number}: needs a usable url, evidence_url and found_by")
            curated.setdefault(row["ori"], []).append((site, row))
    return curated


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


def build(folder=DATA, curated_path=CURATED, refresh=False, log=print):
    """Rebuild the database. The old one is replaced only if everything succeeds."""
    records = sources.download(folder / "raw", refresh, log)
    agencies = sources.read_agencies(folder / "raw")
    units = sources.read_governments(folder / "raw")
    domains = sources.read_domains(folder / "raw")
    curated = read_curated(curated_path)
    unknown = set(curated) - set(agencies)
    if unknown:
        raise sources.SourceError(f"{curated_path.name}: unknown ORI {', '.join(sorted(unknown))}")

    checks = json.loads((folder / CHECKS).read_text()) if (folder / CHECKS).exists() else {}

    partial = folder / "registry.sqlite.partial"
    partial.unlink(missing_ok=True)
    database = sqlite3.connect(partial)
    try:
        with database:
            database.executescript(SCHEMA)
            database.executemany(
                "INSERT INTO source VALUES (:file, :url, :retrieved_at, :sha256)", records)
            for agency, certainty, unit, note, sites in match.link(agencies, units, domains):
                unit = unit or {}
                database.execute(
                    "INSERT INTO agency VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (agency["ori"], agency["agency_name"], agency["state_abbr"],
                     agency["agency_type_name"], agency["counties"], agency.get("latitude"),
                     agency.get("longitude"), certainty, note, unit.get("CENSUS_ID_PID6"),
                     unit.get("UNIT_NAME"), unit.get("CITY"), int(unit.get("POPULATION") or 0)
                     or None))
                sites = [{"url": url, "host": host, "source": "curated", "certainty": "curated",
                          "evidence": row["evidence_url"], "checked_on": row["checked_on"],
                          "check_status": "confirmed"}
                         for (url, host), row in curated.get(agency["ori"], [])] + sites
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

    def coverage(self):
        return self.rows(
            "SELECT type, count(*) AS agencies, count(website) AS with_website, "
            "sum(website_certainty IN ('curated', 'matched')) AS well_matched, "
            "sum(website_check = 'confirmed') AS confirmed, "
            "sum(match = 'ambiguous') AS ambiguous "
            "FROM agencies GROUP BY type ORDER BY agencies DESC")


def draft(agency, sites):
    """An entry for config/departments.yaml, for a person to review. JSON strings are valid YAML."""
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
    hosts = list(dict.fromkeys(hosts))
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
    lines += [f"      - {json.dumps(site['url'])}" for site in sites]
    lines += ["    approved_hosts:"] + [f"      - {json.dumps(host)}" for host in hosts]
    return "\n".join(lines)
