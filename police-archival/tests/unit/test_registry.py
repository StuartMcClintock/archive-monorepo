"""The agency registry, with invented agencies, governments and websites."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import yaml

from police_archive.config import DepartmentsFile
from registry import build, check, match, sources

COLUMNS = ["CENSUS_ID_PID6", "UNIT_NAME", "UNIT_TYPE", "CITY", "STATE", "WEB_ADDRESS",
           "POLITICAL_CODE_DESCRIPTION", "POPULATION", "COUNTY_AREA_NAME", "ACTIVE"]
LEVELS = {"COUNTY": "1 - COUNTY", "TOWNSHIP": "3 - TOWNSHIP"}


def unit(name: str, county: str, web: str = "", state: str = "OH", **more: Any) -> dict[str, str]:
    kind = more.get("kind") or name.split(" OF ")[0]
    return {"CENSUS_ID_PID6": f"{name}/{county}/{state}", "UNIT_NAME": name, "CITY": "SOMEWHERE",
            "UNIT_TYPE": LEVELS.get(kind, "2 - MUNICIPAL"), "STATE": state, "WEB_ADDRESS": web,
            "POLITICAL_CODE_DESCRIPTION": kind, "POPULATION": str(more.get("population", 100)),
            "COUNTY_AREA_NAME": county, "ACTIVE": more.get("active", "Y")}


def agency(ori: str, name: str, counties: str, type_: str = "City", state: str = "OH") -> Any:
    return {"ori": ori, "agency_name": name, "agency_type_name": type_, "counties": counties,
            "state_abbr": state, "latitude": 1.0, "longitude": 2.0}


def domain(name: str, owner: str, type_: str = "City", state: str = "OH") -> dict[str, str]:
    return {"Domain name": name, "Domain type": type_, "Organization name": owner,
            "Suborganization name": "", "City": "", "State": state,
            "Security contact email": "person@example.gov"}


UNITS = [
    unit("CITY OF HURON", "ERIE", "http://www.huron.example.us"),
    unit("TOWNSHIP OF HURON", "ERIE", "http://hurontownship.example.us"),
    unit("CITY OF RENO", "LAMAR", "http://reno-lamar.example.us", "TX"),
    unit("CITY OF RENO", "PARKER", "http://reno-parker.example.us", "TX"),
    unit("COUNTY OF DE KALB", "DE KALB", "www.dekalb.example.us", population=900),
    unit("CITY OF GHOST", "ERIE", active="N"),
    unit("METROPOLITAN GOVERNMENT OF ALPHA-BETA COUNTY", "BETA", "https://alpha.example.us",
         "TN", kind="METROPOLITAN GOVERNMENT"),
]


class MatchingTests(unittest.TestCase):
    def link(self, *agencies: Any, units: Any = UNITS, domains: Any = ()) -> list[Any]:
        found = match.link({a["ori"]: a for a in agencies}, units, list(domains))
        return [(certainty, (gov or {}).get("UNIT_NAME"), [s["host"] for s in sites])
                for _, certainty, gov, _, sites in found]

    def test_city_and_township_with_one_name(self) -> None:
        self.assertEqual(
            self.link(agency("1", "Huron Police Department", "ERIE"),
                      agency("2", "Huron Township Police Department", "ERIE")),
            [("matched", "CITY OF HURON", ["www.huron.example.us"]),
             ("matched", "TOWNSHIP OF HURON", ["hurontownship.example.us"])])

    def test_county_separates_two_cities_with_one_name(self) -> None:
        found = self.link(
            agency("1", "Reno Police Department, Lamar County", "LAMAR", state="TX"),
            agency("2", "Reno Police Department, Parker County", "PARKER", state="TX"),
            agency("3", "Reno Police Department", "NOT SPECIFIED", state="TX"))
        self.assertEqual([hosts for _, _, hosts in found],
                         [["reno-lamar.example.us"], ["reno-parker.example.us"], []])
        self.assertEqual(found[2][0], "ambiguous")

    def test_spacing_merged_governments_and_unknown_places(self) -> None:
        found = self.link(
            agency("1", "DeKalb County Sheriff's Office", "DEKALB", "County"),
            agency("2", "Alpha Metropolitan Police Department", "BETA", state="TN"),
            agency("3", "Northern Regional Police Department", "ERIE"),
            agency("4", "Huron Village Police Department", "ERIE"))
        self.assertEqual([(c, g) for c, g, _ in found],
                         [("matched", "COUNTY OF DE KALB"),
                          ("likely", "METROPOLITAN GOVERNMENT OF ALPHA-BETA COUNTY"),
                          ("none", None), ("none", None)])

    def test_police_domain_is_not_given_to_a_namesake(self) -> None:
        domains = [domain("huronpolice.gov", "Huron Police Department")]
        alone = self.link(agency("1", "Huron Police Department", "ERIE"), domains=domains)
        self.assertEqual(alone[0][2], ["huronpolice.gov", "www.huron.example.us"])
        both = self.link(agency("1", "Huron Police Department", "ERIE"),
                         agency("2", "Huron Township Police Department", "ERIE"), domains=domains)
        self.assertNotIn("huronpolice.gov", both[0][2] + both[1][2])

    def test_town_on_its_countys_host_is_marked_shared(self) -> None:
        units = [unit("COUNTY OF ERIE", "ERIE", "https://erie.example.us"),
                 unit("CITY OF HURON", "ERIE", "https://erie.example.us/huron")]
        agencies = {"1": agency("1", "Huron Police Department", "ERIE"),
                    "2": agency("2", "Erie County Sheriff's Office", "ERIE", "County")}
        sites = [row[4][0]["certainty"] for row in match.link(agencies, units, [])]
        self.assertEqual(sites, ["shared_host", "matched"])

    def test_unusable_addresses(self) -> None:
        for address in ("", "n/a", "facebook.com/huronpd", "a@b.example", "ftp://x.example",
                        "http://10.0.0.1/", "https://x.example:8443/", "sites.google.com/x"):
            self.assertIsNone(match.website(address), address)
        self.assertEqual(match.website("HTTP://WWW.Huron.example.us"),
                         ("https://www.huron.example.us/", "www.huron.example.us"))


class CheckTests(unittest.TestCase):
    def check(self, replies: dict[str, Any], url: str = "https://www.huron.example.us/") -> Any:
        return check.check(url, {"HURON"}, lambda u: replies.get(u, (0, "", "")))

    def test_statuses(self) -> None:
        url = "https://www.huron.example.us/"
        title = "<title>City of\n Huron</title>"
        for reply, expected in [
            ((200, url, title), "confirmed"),
            ((200, "https://new.example.org/", title), "confirmed"),
            ((200, "https://trees.example.com/", "<title>Tree care</title>"), "elsewhere"),
            ((403, "https://trees.example.com/", ""), "elsewhere"),
            ((200, "https://oh.gov/", "<title>Home</title>"), "unconfirmed"),
            ((200, url, "<title>Huron: Maintenance Notice</title>"), "unconfirmed"),
            ((403, url, ""), "refused"),
            ((404, url, title), "unreachable"),
            ((200, "http://www.huron.example.us/", title), "unreachable"),
        ]:
            self.assertEqual(self.check({url: reply})["status"], expected, reply)

    def test_tries_the_address_without_www_and_drops_the_query(self) -> None:
        bare = "https://huron.example.us/"
        result = self.check({bare: (200, bare + "main?session=1", "<title>Huron</title>")})
        self.assertEqual((result["status"], result["final_url"]), ("confirmed", bare + "main"))


class BuildTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        raw = self.folder / "raw"
        raw.mkdir()
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "General Purpose"
        sheet.append(COLUMNS)
        for row in UNITS:
            sheet.append([row[column] or None for column in COLUMNS])
        workbook = io.BytesIO()
        book.save(workbook)
        with zipfile.ZipFile(raw / "census_governments.zip", "w") as archive:
            archive.writestr("units.xlsx", workbook.getvalue())
        with open(raw / "dotgov_domains.csv", "w", newline="") as stream:
            writer = csv.DictWriter(stream, list(domain("", "")))
            writer.writeheader()
            writer.writerow(domain("huronpolice.gov", "Huron Police Department"))
            writer.writerow(domain("huronzoo.gov", "City of Huron"))
        for state in sources.STATES:
            rows = [agency(f"{state}0000000", "State Patrol", "ANY", "State Police", state)]
            if state == "OH":
                rows.append(agency("OH0220100", "Huron Police Department", "ERIE"))
                rows.append(agency("OH0190000", "DeKalb County Sheriff's Office", "DEKALB",
                                   "County"))
            (raw / f"fbi_{state}.json").write_text(json.dumps({"ANY": rows}))
        for name, url in sources.files():
            (raw / f"{name}.source.json").write_text(json.dumps(
                {"file": name, "url": url, "retrieved_at": "2026-01-01", "sha256": "0"}))
        self.curated = self.folder / "curated.csv"
        self.write_curated()

    def write_curated(self, *lines: str) -> None:
        header = "ori,url,evidence_url,found_by,checked_on,note"
        self.curated.write_text("\n".join([header, *lines]) + "\n")

    def registry(self) -> build.Registry:
        build.build(self.folder, self.curated, log=lambda _: None)
        registry = build.Registry(self.folder)
        self.addCleanup(registry.close)
        return registry

    def test_search_and_coverage(self) -> None:
        registry = self.registry()
        found = registry.search(state="oh", has_website=True)
        self.assertEqual([row["ori"] for row in found], ["OH0190000", "OH0220100"])
        self.assertEqual(found[1]["website"], "https://huronpolice.gov/")
        self.assertEqual(len(registry.search(has_website=False, limit=99)), len(sources.STATES))
        with self.assertRaises(sources.SourceError):
            registry.get("XX")

    def test_draft_is_a_valid_department_entry(self) -> None:
        text = build.draft(*self.registry().get("oh0220100"))
        entry = DepartmentsFile.model_validate(
            {"schema_version": 1, "departments": yaml.safe_load(text)}).departments[0]
        self.assertEqual(entry.id, "huron-pd-oh0220100")
        self.assertEqual(entry.seed_urls,
                         ["https://huronpolice.gov/", "https://www.huron.example.us/"])
        self.assertEqual(entry.approved_hosts, ["huronpolice.gov", "www.huronpolice.gov",
                                                "www.huron.example.us"])

    def test_failed_checks_remove_a_website(self) -> None:
        checked = {"checked_on": "2026-01-01", "title": "", "final_url": None}
        (self.folder / build.CHECKS).write_text(json.dumps({
            "https://huronpolice.gov/": checked | {"status": "unreachable"},
            "https://huronzoo.gov/": checked | {"status": "unreachable"},
            "https://www.huron.example.us/": checked | {
                "status": "elsewhere", "final_url": "https://trees.example.com/"}}))
        registry = self.registry()
        self.assertIsNone(registry.search("Huron")[0]["website"])
        with self.assertRaisesRegex(sources.SourceError, "no usable website"):
            build.draft(*registry.get("OH0220100"))

    def test_curated_website_comes_first_and_needs_evidence(self) -> None:
        self.write_curated("OH0220100,https://pd.example.org/,https://oh.gov/a,person,2026-01-01,")
        self.assertEqual(self.registry().search("Huron")[0]["website"], "https://pd.example.org/")
        for line, message in [("OH0220100,https://pd.example.org/,,person,,", "line 2"),
                              ("XX,https://a.example/,https://oh.gov/,person,,", "unknown ORI")]:
            self.write_curated(line)
            with self.assertRaisesRegex(sources.SourceError, message):
                self.registry()

    def test_failed_build_keeps_the_old_database(self) -> None:
        self.registry()
        before = (self.folder / "registry.sqlite").read_bytes()
        (self.folder / "raw" / "fbi_WY.json").write_text("{}")
        with self.assertRaisesRegex(sources.SourceError, "fbi_WY"):
            self.registry()
        self.assertEqual((self.folder / "registry.sqlite").read_bytes(), before)

    def test_contact_emails_are_not_stored(self) -> None:
        self.registry()
        self.assertNotIn(b"person@example", (self.folder / "registry.sqlite").read_bytes())
