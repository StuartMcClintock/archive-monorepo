"""The agency registry, with invented agencies, governments and websites."""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import openpyxl
import yaml

from police_archive.config import DepartmentsFile
from police_archive.finder.models import AgencyList
from police_archive.scout.models import (
    DepartmentMap,
    Example,
    FileReading,
    FoundDocuments,
    OutsideHost,
)
from registry import build, check, findings, match, sources
from registry import __main__ as cli
from police_archive.finder.places import names_state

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

    def test_local_checker_pins_every_hop_and_blocks_private_destinations(self) -> None:
        reply = Mock(returncode=0, stdout=(check.MARK + "302 https://other.example/").encode())
        public = (None, None, None, None, ("8.8.8.8", 443))
        private = (None, None, None, None, ("10.0.0.1", 443))
        with (patch("socket.getaddrinfo", side_effect=[[public], [private, public]]),
              patch("subprocess.run", return_value=reply) as run):
            self.assertEqual(check.fetch("https://city.example/")[0], 0)
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertIn("city.example:443:8.8.8.8", command)
            self.assertIn("=https", command)
            self.assertNotIn("--location", command)
            self.assertEqual(command[1], "--disable")
            self.assertIn("--globoff", command)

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
        self.findings = self.folder / "findings.csv"
        self.write_findings()

    def write_findings(self, *lines: str) -> None:
        self.findings.write_text("\n".join([",".join(findings.FIELDS), *lines]) + "\n")

    def registry(self) -> build.Registry:
        build.build(self.folder, self.findings, log=lambda _: None)
        registry = build.Registry(self.folder)
        self.addCleanup(registry.close)
        return registry

    def test_offline_import_preserves_exclusions_and_decisions(self) -> None:
        registry = self.registry()
        path = self.folder / "results.json"
        def item(url: str) -> dict[str, str]:
            return {"ori": "OH0220100", "url": url, "evidence_url": url}
        site = "https://huronpolice.gov/"
        batch = {"run_id": "20261225T121314Z-abcdef12", "schema_version": 1, "model": "m",
                 "proposals": [item(site), item("https://sites.google.com/")]}
        path.write_text(json.dumps(batch))
        with (patch.multiple(cli, DATA=self.folder, FINDINGS=self.findings),
              patch("subprocess.run", side_effect=AssertionError),
              patch("urllib.request.urlopen", side_effect=AssertionError)):
            cli._import_finder(registry, [path, path])
            rows = findings.read(self.findings)
            self.assertEqual([r["status"] for r in rows], ["proposed"])
            findings.decide(rows, "OH0220100", [], "rejected")
            findings.write(self.findings, rows)
            cli._import_finder(registry, [path])
            report = self.folder / "checks.json"
            doc = {"schema_version": 1, "run_id": batch["run_id"],
                   "checked_at": "2026-12-26T12:13:14Z",
                   "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                   "checks": [{**i, "status": "failed"} for i in batch["proposals"]]}
            report.write_text(json.dumps(doc))
            cli._import_finder(registry, [report], checks=True, approve_official=True)
            self.assertEqual(findings.read(self.findings)[0]["status"], "rejected")
            for invalid in ({"source_sha256": "0" * 64}, {"checks": doc["checks"][::-1]}):
                report.write_text(json.dumps({**doc, **invalid}))
                with self.assertRaises(sources.SourceError):
                    cli._import_finder(registry, [report], checks=True)
            (self.folder / "raw/fbi_TX.json").unlink()
            with self.assertRaisesRegex(sources.SourceError, "missing cached"):
                cli._import_finder(registry, [path])
            self.assertEqual(findings.read(self.findings)[0]["status"], "rejected")
            db = build.Registry(self.folder)
            self.addCleanup(db.close)
            self.assertEqual(len(db.rows("SELECT * FROM finder_proposal")), 2)

    def test_approve_all(self) -> None:
        old = "ori,url,use,status,evidence_url,found_by,checked_on,note\n"
        self.findings.write_text(old + "\n".join(
            f"{ori},{url},{use},{status},{url},finder,,seen" for ori, url, use, status in [
                ("OH0220100", "https://a.example.org/", "website", "proposed"),
                ("OH0220100", "https://b.example.org/", "website", "rejected"),
                ("OH0220100", "https://files.example.org/", "outside_host", "proposed"),
                ("OH0190000", "https://c.example.org/", "website", "proposed")]) + "\n")
        rows = findings.read(self.findings)
        next(row for row in rows if row["ori"] == "OH0190000")["result"] = "failed"
        findings.write(self.findings, rows)
        self.registry()

        def run(*words: str) -> tuple[str, dict[str, str]]:
            rebuild = build.build
            with (patch.object(cli, "FINDINGS", self.findings),
                  patch.object(cli, "Registry", lambda: build.Registry(self.folder)),
                  patch.object(cli, "build", lambda **more: rebuild(
                      self.folder, self.findings, **more)),
                  contextlib.redirect_stdout(io.StringIO()) as out,
                  contextlib.redirect_stderr(io.StringIO())):
                self.assertEqual(cli.main([*words]), 0)
            return out.getvalue(), {row["host"][0]: row["status"]
                                    for row in findings.read(self.findings)}

        for wrong in (["approve"], ["approve", "OH0220100", "--all"],
                      ["approve", "OH0220100", "--state", "OH"], ["reject", "--all"]):
            with self.assertRaises(SystemExit):
                run(*wrong)
        text, _ = run("review")
        self.assertLess(text.index("== failed"), text.index("== unchecked"))
        self.assertIn("1 proposal(s): 1 failed", run("review", "--result", "failed")[0])
        self.assertIn("approved 0", run("approve", "--all", "--state", "TX")[0])
        self.assertEqual(run("approve", "--all", "--result", "failed")[1],
                         {"a": "proposed", "b": "rejected", "c": "approved", "f": "proposed"})
        text, statuses = run("approve", "--all")
        self.assertIn("1 outside host(s) left", text)
        self.assertEqual(statuses,
                         {"a": "approved", "b": "rejected", "c": "approved", "f": "proposed"})
        # Approved unseen, although the check failed: the registry must not call it confirmed.
        registry = build.Registry(self.folder)
        self.addCleanup(registry.close)
        site = registry.get("OH0190000")[1][0]
        self.assertEqual((site["host"], site["check_status"]), ("c.example.org", "unconfirmed"))
        self.assertTrue(registry.findings("OH0190000")[0]["note"].startswith("Approved in bulk"))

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

    def test_only_approved_findings_count_and_all_need_evidence(self) -> None:
        site = "OH0220100,https://pd.example.org/,website,{},https://oh.gov/a,person,2026-01-01,"
        for status, first in [("approved", "https://pd.example.org/"),
                              ("proposed", "https://huronpolice.gov/"),
                              ("rejected", "https://huronpolice.gov/")]:
            self.write_findings(site.format(status))
            registry = self.registry()
            self.assertEqual(registry.search("Huron")[0]["website"], first, status)
            drafted = build.draft(*registry.get("OH0220100"), registry.findings("OH0220100"))
            self.assertEqual("pd.example.org" in drafted, status == "approved")
        for line, message in [
            ("OH0220100,https://pd.example.org/,website,approved,,person,,", "line 2"),
            ("OH0220100,https://pd.example.org/,website,maybe,https://oh.gov/,person,,", "line 2"),
            ("XX,https://a.example/,website,approved,https://oh.gov/,person,,", "unknown ORI"),
        ]:
            self.write_findings(line)
            with self.assertRaisesRegex(sources.SourceError, message):
                self.registry()

    def test_a_rejected_website_disappears_even_if_an_official_source_lists_it(self) -> None:
        self.registry()
        rows = findings.read(self.findings)
        findings.decide(rows, "OH0220100", ["https://huronpolice.gov/"], "rejected")
        findings.write(self.findings, rows)
        self.assertEqual(self.registry().search("Huron")[0]["website"],
                         "https://www.huron.example.us/")

    def test_agencies_for_the_finder(self) -> None:
        gone = {"checked_on": "2026-01-01", "title": "", "final_url": None,
                "status": "unreachable"}
        (self.folder / build.CHECKS).write_text(json.dumps(dict.fromkeys(
            ["https://huronpolice.gov/", "https://huronzoo.gov/",
             "https://www.huron.example.us/"], gone)))
        row = "OH0220100,https://pd.example.org/,website,{},https://oh.gov/a,person,2026-01-01,"
        self.write_findings(row.format("rejected"))
        listed = AgencyList.model_validate(self.registry().missing())
        self.assertEqual([(a.ori, a.place, a.rejected_hosts) for a in listed.agencies],
                         [("OH0220100", "HURON", ["pd.example.org"])])
        self.write_findings(row.format("proposed"))  # Waits for a person, not for the finder.
        self.assertEqual(self.registry().missing()["agencies"], [])

    def test_from_a_scouts_map_to_a_draft(self) -> None:
        site, vendor = "https://huronpolice.gov", "https://files.vendor.example/huron"
        found = DepartmentMap(
            department_id="huron-pd-oh0220100", name="Huron", state="OH", run_id="r",
            scouted_at="2026-01-01T00:00:00Z", model="m", status="mapped", stop_reason="finished",
            police_page=f"{site}/about",
            documents=[
                FoundDocuments(kind="calls_for_service", name="Call log", page_url=f"{site}/logs",
                               page_title="L", keeps_only_recent=True),
                FoundDocuments(kind="other", name="=Force reports", page_url=f"{site}/force",
                               page_title="F", archive_gap="likely", archive_gap_reason="Form.",
                               described_from="file", examples=[
                                   Example(url=f"{site}/1", label="1", roles=["oldest"]),
                                   Example(url=f"{site}/2", label="2", roles=["typical", "newest"],
                                           file=FileReading(read=True, format="pdf",
                                                            detail="pages:3")),
                                   Example(url=f"{site}/3", label="3", roles=["typical"])]),
            ],
            outside_hosts=[OutsideHost(host="files.vendor.example", example_url=vendor,
                                       linked_from=f"{site}/logs", label="=cmd()", kind=None)],
        )
        path = self.folder / "map.json"
        path.write_text(found.model_dump_json())
        rows: list[Any] = []
        maps = self.folder / "maps"
        self.assertEqual(findings.add_map(path, rows, {"OH0220100"}, maps), ("OH0220100", 3))
        self.assertEqual(findings.add_map(path, rows, {"OH0220100"}, maps), ("OH0220100", 0))
        with self.assertRaisesRegex(sources.SourceError, "--ori"):
            findings.add_map(path, rows, {"OH9999999"}, maps)
        self.assertEqual({row["status"] for row in rows}, {"proposed"})
        saved = found.model_dump(mode="json")
        self.assertIn("KEEPS ONLY RECENT", findings.summarize(saved)[0])
        self.assertIn("missing from web archives: likely. Form.", findings.summarize(saved)[1])
        saved["outside_hosts"].append(
            saved["outside_hosts"][0] | {"kind": "other", "name": "Stops"})
        listed = list(findings.series("OH0220100", {"state": "OH", "name": "Huron"}, saved))
        self.assertEqual([(row["name"], row["page_url"]) for row in listed],
                         [("Call log", f"{site}/logs"), ("Force reports", f"{site}/force"),
                          ("Stops", f"{site}/logs")])
        self.assertEqual(listed[2]["example_url"], vendor)
        self.assertEqual([listed[1][name] for name in (
            "example_url", "example_file", "oldest_url", "newest_url", "other_urls")],
            [f"{site}/2", "read, pdf, pages:3", f"{site}/1", f"{site}/2", f"{site}/3"])
        self.assertIn(f"typical/newest: {site}/2", findings.summarize(saved)[1])
        older = saved | {"outside_hosts": [], "documents": [{
            "kind": "other", "name": "Old", "page_url": site,
            "examples": [{"url": f"{site}/{n}", "label": ""} for n in "12"]}]}
        (row,) = findings.series("OH0220100", {"state": "OH", "name": "Huron"}, older)
        self.assertEqual((row["example_url"], row["other_urls"]), (f"{site}/1", f"{site}/2"))
        old = {"kind": "use_of_force", "access": "files", "updates": "yearly", "page_url": site}
        self.assertTrue(findings.summarize({"documents": [old]})[0].startswith("use_of_force, "))

        def seeds() -> Any:
            findings.write(self.findings, rows)
            registry = self.registry()
            text = build.draft(*registry.get("OH0220100"), registry.findings("OH0220100"))
            return DepartmentsFile.model_validate(
                {"schema_version": 1, "departments": yaml.safe_load(text)}).departments[0]

        self.assertNotIn(f"{site}/logs", seeds().seed_urls)
        # Approving everything leaves out the outside host, which has to be named.
        findings.decide(rows, "OH0220100", [], "approved")
        entry = seeds()
        self.assertEqual(entry.seed_urls[:3], [f"{site}/logs", f"{site}/about", f"{site}/"])
        self.assertEqual(entry.third_party_hosts, [])
        findings.decide(rows, "OH0220100", [vendor], "approved")
        self.assertEqual([host.host for host in seeds().third_party_hosts],
                         ["files.vendor.example"])
        self.assertEqual(self.registry().search("Huron")[0]["police_page"], f"{site}/about")

    def test_a_sample_is_varied_and_repeatable(self) -> None:
        def row(number: int, **more: Any) -> dict[str, Any]:
            return {"ori": f"X{number:03}", "state": f"S{number % 5}", "type": "City",
                    "population": 5_000, "website": f"https://www.s{number}.example/"} | more

        rows = [row(n) for n in range(100)]
        rows += [row(n, population=300_000) for n in range(100, 103)]
        rows += [row(n, type="County") for n in range(200, 230)]
        rows += [row(300, website="https://s100.example/", population=300_000)]  # The same site.
        registry = Mock()
        registry.rows.side_effect = lambda *_: [dict(item) for item in rows]
        registry.get.side_effect = lambda ori: ({"ori": ori}, [])
        chosen = build.sample(registry, 40, ["X050"], {"X101"})
        self.assertEqual(chosen, build.sample(registry, 40, ["X050"], {"X101"}))
        self.assertNotEqual(chosen, build.sample(registry, 40, ["X050"], {"X101"}, seed=2))
        self.assertEqual((len(chosen), len(set(chosen)), chosen[0]), (40, 40, "X050"))
        self.assertNotIn("X101", chosen)
        self.assertEqual(len({"X100", "X300"} & set(chosen)), 1)
        self.assertIn("X102", chosen)
        towns = [int(ori[1:]) % 5 for ori in chosen[1:] if ori < "X100"]
        self.assertLessEqual(max(map(towns.count, range(5))) - min(map(towns.count, range(5))), 2)
        self.assertGreater(sum("X200" <= ori < "X300" for ori in chosen), 10)
        self.assertLess(len(build.sample(registry, 999)), 135)  # Everything there is.

    def test_one_police_page_at_a_time(self) -> None:
        rows: list[Any] = []
        for page in ("https://huron.example.us/old", "https://huron.example.us/new"):
            findings._add(rows, "OH0220100", page, "police_page", "proposed", page, "scout", "")
            findings.decide(rows, "OH0220100", [page], "approved")
        self.assertEqual([row["status"] for row in rows], ["replaced", "approved"])


class ProposalTests(unittest.TestCase):
    """What the registry does with the finder's results, whatever those claim."""

    GOV = "https://www.huronohio.gov/"
    RUN = "20261225T121314Z-abcdef12"

    def add(self, url: str = GOV, title: str = "City of Huron", state: str = "OH",
            ok: bool = True, final: str = "", domains: Any = None, others: Any = (),
            approve: bool = True) -> str:
        return self.rows(url, title, state, ok, final, domains, others, approve)[0]["status"]

    def rows(self, url: str = GOV, title: str = "City of Huron", state: str = "OH",
             ok: bool = True, final: str = "", domains: Any = None, others: Any = (),
             approve: bool = True, **more: Any) -> Any:
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder)
            path = cache / (self.RUN + ".json")
            item = {"ori": "OH0000001", "url": url, "evidence_url": url + "about",
                    "basis": "=trust me", "names_place": True, "names_state": True}
            batch = {"schema_version": 1, "model": "m", "run_id": self.RUN, "proposals": [item]}
            path.write_text(json.dumps(batch))
            agencies = [{"ori": ori, "name": name, "type": "City", "state": "OH",
                         "match": "none"} for ori, name in
                        [("OH0000001", "Huron Police Department"), *others]]
            owners = [domain("huronohio.gov", "City of Huron")] if domains is None else domains
            rows: list[Any] = []
            findings.add_proposals(batch, rows, {"OH0000001"})
            self.assertEqual(rows[0]["status"], "proposed")
            report = cache / "report.json"
            report.write_text(json.dumps({
                "schema_version": 1, "run_id": self.RUN,
                "checked_at": "2026-12-26T12:13:14Z",
                "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "checks": [{"ori": item["ori"], "url": url, "title": title, "state": state,
                            "status": "ok" if ok else "failed", "redirected": bool(final),
                            "final_url": final or url, **more}]}))
            for _ in range(2):  # Applying a report again changes nothing.
                findings.apply_checks(report, cache, rows, agencies, owners, approve)
            return rows

    def test_official_approval_requires_explicit_opt_in(self) -> None:
        self.assertEqual(self.add(approve=False), "proposed")
        self.assertEqual(self.add(), "approved")

    def test_everything_less_certain_waits_for_a_person(self) -> None:
        for name, case in {
            "not .gov": {"url": "https://huron.example.us/"},
            "not registered": {"domains": []},
            "another owner": {"domains": [domain("huronohio.gov", "City of Sandusky")]},
            "another state": {"domains": [domain("huronohio.gov", "City of Huron", state="SD")]},
            "a county": {"domains": [domain("huronohio.gov", "Huron County", "County")]},
            "a court": {"domains": [domain("huronohio.gov", "Huron Municipal Court")]},
            "no state on the page": {"state": "TX"},
            "a placeholder": {"title": "Huron: coming soon"},
            "refused": {"ok": False},
            "a namesake": {"others": [("2", "Huron City Police Department")]},
        }.items():
            self.assertEqual(self.add(**case), "proposed", name)

    def test_failures_and_redirects_remain_proposed(self) -> None:
        self.assertEqual(self.add(ok=False), "proposed")
        self.assertEqual(self.add(final="https://other.example/"), "proposed")
        self.assertEqual(self.add(final=self.GOV), "proposed")

    def test_results_and_reasons(self) -> None:
        for expected, case in [("match", {}), ("unclear", {"state": "TX"}),
                               ("unclear", {"title": "Huron: coming soon"}),
                               ("redirect", {"final": self.GOV + "home"}),
                               ("failed", {"ok": False, "reason": "http_404"})]:
            rows = self.rows(approve=False, **case)
            self.assertEqual([row["result"] for row in rows], [expected])
        self.assertIn("EC2: failed, http_404.", rows[0]["note"])
        with self.assertRaises(sources.SourceError):
            self.rows(ok=False, reason="Text from a website")

    def test_a_redirect_target_becomes_its_own_proposal(self) -> None:
        rows = self.rows(final="https://huron.example.org/home")
        self.assertEqual([(r["url"], r["status"], r["result"]) for r in rows],
                         [(self.GOV, "proposed", "redirect"),
                          ("https://huron.example.org/home", "proposed", "match")])
        self.assertEqual(rows[1]["evidence_url"], self.GOV)
        for case in ({"final": "https://sites.google.com/huron"}, {"final": "https://[bad"},
                     {"final": "https://127.0.0.1/"}, {"final": "https://router.lan/"},
                     {"final": "https://seller.example/", "title": "huronohio.gov is for sale"},
                     {"final": "https://seller.example/", "state": ""}):
            self.assertEqual(len(self.rows(**case)), 1, case)

    def test_state_names(self) -> None:
        for text, state, expected in [("Reno, TX", "TX", True), ("Reno, Nevada", "TX", False),
                                      ("West Virginia", "VA", False), ("in or out", "OR", False)]:
            self.assertIs(names_state(text, state), expected, text)

    def test_text_from_websites_is_made_harmless(self) -> None:
        self.assertEqual(findings.clean("=HYPERLINK(1)\x1b[2J\n x"), "HYPERLINK(1) [2J x")
